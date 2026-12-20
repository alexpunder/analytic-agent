"""Контракты инструментов и публикация проверенного резюме OR-005."""

import asyncio
import json
import threading

import httpx
import pytest
from fastmcp import Client
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from src.agent.runtime import create_runtime
from src.llm import ChatSettings, ReplyStatus, stream_reply
from src.mcp.server import create_server
from src.reports.owners import service as pipeline
from src.reports.owners.grounding import POLICY, owner_parts
from src.reports.owners.models import OwnerReportRequest
from src.reports.owners.scenarios import OwnerReportInvocation
from src.reports.owners.summary import OwnerReportView

pytestmark = pytest.mark.anyio


@pytest.fixture
def owners_runtime(monkeypatch):
    async def no_network(*args, **kwargs):
        pytest.fail("Реальный HTTP запрещён в mock-тесте")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", no_network)
    monkeypatch.setenv("AGENT_OWNER_REPORTS_ENABLED", "true")
    monkeypatch.setenv("WB_ENABLED", "true")
    monkeypatch.setenv("ONEC_ENABLED", "true")
    return create_runtime()


@pytest.mark.parametrize("selection", ["valid", "invented", "claim", "error"])
async def test_chat_checks_model_fact_selection(owners_runtime, monkeypatch, selection):
    expected = []

    async def generate(messages, info):
        parts = owner_parts(messages)
        if not parts:
            yield {
                0: DeltaToolCall(
                    name="create_owner_report",
                    json_args='{"period":"demo"}',
                    tool_call_id="owner-report",
                )
            }
            return
        view = OwnerReportView.model_validate(parts[-1].content)
        assert view.run.status == "ready"
        expected.append(view.facts[-1].text)
        if selection == "error":
            raise UnexpectedModelBehavior("Сбой генерации после загрузки")
        if selection == "claim":
            yield "Операционная прибыль 999777 ₽ из-за роста спроса."
        else:
            yield json.dumps(
                {
                    "fact_ids": [
                        view.facts[-1].id if selection == "valid" else "invented"
                    ]
                }
            )

    monkeypatch.setattr("src.llm.create_runtime", lambda: owners_runtime)
    monkeypatch.setattr(
        "src.llm.OpenAIChatModel",
        lambda *a, **k: FunctionModel(stream_function=generate),
    )
    history, status = [], ReplyStatus()
    chunks = [
        chunk
        async for chunk in stream_reply(
            "Собери демонстрационный отчёт руководителю",
            history,
            ChatSettings(_env_file=None),
            status=status,
        )
    ]
    assert len(chunks) == 1
    text = chunks[0]
    assert "Данные частичные" in text
    assert "999777" not in text and "invented" not in text
    assert status.grounding_policy == POLICY
    assert status.owner_report_id
    assert (
        await owners_runtime.owner_reports.get(status.owner_report_id)
    ).status == "ready"
    if selection == "valid":
        assert status.fact_count == 1
        assert expected[0] in text
    else:
        assert "Показано шаблонное резюме" in text


async def test_model_failure_before_tool_reports_missing_confirmation(
    owners_runtime, monkeypatch
):
    async def generate(messages, info):
        if not owner_parts(messages):
            raise UnexpectedModelBehavior("Сбой до вызова инструмента")
        yield "Недостижимая ветка"

    monkeypatch.setattr("src.llm.create_runtime", lambda: owners_runtime)
    monkeypatch.setattr(
        "src.llm.OpenAIChatModel",
        lambda *a, **k: FunctionModel(stream_function=generate),
    )
    status = ReplyStatus()
    answer = [
        chunk
        async for chunk in stream_reply(
            "Собери отчёт руководителю за 30 ноября 2026 года",
            [],
            ChatSettings(_env_file=None),
            status=status,
        )
    ]
    assert answer == ["Модель остановилась до подтверждения запуска отчёта."]
    assert status.owner_report_id is None and status.grounding_status == "unconfirmed"


async def test_owner_tools_publication_and_scoped_read(owners_runtime, monkeypatch):
    async with Client(create_server(owners_runtime)) as client:
        schema = {tool.name: tool for tool in await client.list_tools()}
        assert not schema["create_owner_report"].annotations.read_only_hint
        assert schema["create_owner_report"].annotations.idempotent_hint
        assert not schema["create_owner_report"].annotations.destructive_hint
        assert schema["get_owner_report"].annotations.read_only_hint
        assert schema["create_owner_report"].output_schema

        async def call(name, args):
            payload = await client.call_tool(name, args)
            return OwnerReportView.model_validate_json(payload.content[0].text)

        assert (await call("create_owner_report", {})).run is None
        assert (
            await call("create_owner_report", {"week_start": "2026-12-07"})
        ).run is None
        view = await call("create_owner_report", {"week_start": "2026-11-30"})
        assert view.run.status == "ready"
        assert (await call("get_owner_report", {"report_id": view.run.id})) == view
    monkeypatch.setenv("AGENT_OWNER_ID", "foreign")
    async with Client(create_server(create_runtime())) as client:
        payload = await client.call_tool("get_owner_report", {"report_id": view.run.id})
        assert OwnerReportView.model_validate_json(payload.content[0].text).run is None
    monkeypatch.setenv("WB_MODE", "live")
    assert "create_owner_report" not in create_runtime().tools.names


async def test_build_survives_cancelled_request(owners_runtime, monkeypatch):
    load = pipeline.load_demo_inputs
    entered, release = threading.Event(), threading.Event()

    async def hold(*args, **kwargs):
        entered.set()
        if not await asyncio.to_thread(release.wait, 10):
            raise TimeoutError
        return await load(*args, **kwargs)

    monkeypatch.setattr(pipeline, "load_demo_inputs", hold)
    service = owners_runtime.owner_reports
    request = OwnerReportInvocation(
        origin="chat", parameters=OwnerReportRequest(week_start="2026-11-30")
    )
    task = asyncio.create_task(service.start(request, wait_seconds=8))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        running = await service.start(request)
        assert running.status == "running"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    async with asyncio.timeout(12):
        while (status := await service.status(running.id)).status == "running":
            await asyncio.sleep(0.05)
    assert status.status == "ready"
