"""Механика агента/MCP/UI и запрет публикации неподтверждённого черновика."""

import json
from pathlib import Path

import pytest
from fastmcp import Client
from pydantic_ai.messages import ModelResponse, ToolReturnPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from streamlit.testing.v1 import AppTest

from src.agent.runtime import create_runtime
from src.analytics.onec_grounding import build_onec_answer, has_onec_context, onec_parts
from src.llm import ChatSettings, ReplyStatus, stream_reply
from src.mcp.server import create_server

pytestmark = pytest.mark.anyio


@pytest.fixture
def runtime(monkeypatch):
    monkeypatch.setenv("ONEC_ENABLED", "true")
    return create_runtime()


def model():
    async def generate(messages, info):
        if not onec_parts(messages):
            yield {
                0: DeltaToolCall(
                    name="get_onec_retail_summary",
                    json_args='{"week_start":"2026-11-30","include_yoy":true}',
                    tool_call_id="onec",
                )
            }
        else:
            yield "Прибыль 999777, причиной является рост спроса"

    return FunctionModel(stream_function=generate)


async def test_mcp_and_agent_schemas_and_calls(runtime):
    tools = {t.name: t for t in runtime.tools.agent_tools()}
    async with Client(create_server(runtime)) as client:
        published = {t.name: t for t in await client.list_tools()}
        for name in (
            "get_onec_retail_summary",
            "get_onec_retail_details",
            "get_onec_metric_definition",
            "get_onec_channel_summary",
        ):
            assert published[name].annotations.read_only_hint
            assert published[name].output_schema
            assert tools[name].description and published[name].description
            for schema in (
                tools[name].function_schema.json_schema,
                published[name].input_schema,
            ):
                assert all(p.get("description") for p in schema["properties"].values())
        result = await client.call_tool(
            "get_onec_retail_summary", {"week_start": "2026-11-30"}
        )
        assert not result.is_error
        content = result.data
        if not isinstance(content, dict):
            content = json.loads(result.content[0].text)
        detail = await client.call_tool(
            "get_onec_retail_details",
            {"calculation_id": content["calculation_id"], "limit": 1},
        )
        assert not detail.is_error
        bad = await client.call_tool(
            "get_onec_retail_details",
            {"calculation_id": content["calculation_id"], "limit": 11},
            raise_on_error=False,
        )
        assert bad.is_error


async def test_canonical_stream_and_followup(runtime, monkeypatch):
    monkeypatch.setattr("src.llm.create_runtime", lambda: runtime)
    monkeypatch.setattr("src.llm.OpenAIChatModel", lambda *a, **k: model())
    history, status = [], ReplyStatus()
    text = "".join(
        [
            c
            async for c in stream_reply(
                "Сводка розницы 1С за 2026-11-30",
                history,
                ChatSettings(_env_file=None),
                status=status,
            )
        ]
    )
    assert "1600.10" in text and "999777" not in text
    assert "синтетические" in text and status.grounding_policy == "onec-grounded-v1"
    assert status.model_draft == "Прибыль 999777, причиной является рост спроса"
    assert has_onec_context([history[-1]])
    assert "wb_grounding_policy" not in history[-1].metadata
    assert history[-1].parts[-1].content == text

    async def unconfirmed(messages, info):
        yield "Ещё 999777"

    monkeypatch.setattr(
        "src.llm.OpenAIChatModel",
        lambda *a, **k: FunctionModel(stream_function=unconfirmed),
    )
    followup = "".join(
        [
            c
            async for c in stream_reply(
                "А прибыль?", history, ChatSettings(_env_file=None)
            )
        ]
    )
    assert "999777" not in followup and "Не удалось подтвердить" in followup


async def test_explicit_onec_without_tools_cannot_invent(monkeypatch):
    async def text(messages, info):
        yield "Выручка 999777"

    monkeypatch.setattr(
        "src.llm.OpenAIChatModel", lambda *a, **k: FunctionModel(stream_function=text)
    )
    output = "".join(
        [c async for c in stream_reply("Выручка 1С", [], ChatSettings(_env_file=None))]
    )
    assert "999777" not in output
    assert build_onec_answer([]).status == "unverified"


async def test_mixed_scope_retains_both_markers(runtime, monkeypatch):
    monkeypatch.setattr("src.llm.create_runtime", lambda: runtime)
    monkeypatch.setattr("src.llm.OpenAIChatModel", lambda *a, **k: model())
    history = []
    output = "".join(
        [
            c
            async for c in stream_reply(
                "Сводка розницы 1С и выручка WB за 2026-11-30",
                history,
                ChatSettings(_env_file=None),
            )
        ]
    )
    assert "1600.10" in output and "999777" not in output
    assert history[-1].metadata["onec_grounding_policy"] == "onec-grounded-v1"
    assert history[-1].metadata["wb_grounding_policy"] == "wb-grounded-v1"


async def test_bad_snapshot_id_is_correctable_without_hidden_collection(
    runtime, monkeypatch
):
    async def generate(messages, info):
        parts = onec_parts(messages)
        if not parts:
            args = '{"channel":"golden_apple","week_start":"2026-11-30","snapshot_id":"invented"}'
        elif len(parts) == 1:
            content = parts[0].content
            data = (
                content.model_dump(mode="json")
                if hasattr(content, "model_dump")
                else content
            )
            assert data["kind"] == "onec_tool_issue"
            args = '{"channel":"golden_apple","week_start":"2026-11-30"}'
        else:
            yield "Прибыль 999777"
            return
        yield {
            0: DeltaToolCall(
                name="get_onec_channel_summary",
                json_args=args,
                tool_call_id=str(len(parts)),
            )
        }

    monkeypatch.setattr("src.llm.create_runtime", lambda: runtime)
    monkeypatch.setattr(
        "src.llm.OpenAIChatModel",
        lambda *a, **k: FunctionModel(stream_function=generate),
    )
    history = []
    text = "".join(
        [
            c
            async for c in stream_reply(
                "Отгрузки ЗЯ 1С", history, ChatSettings(_env_file=None)
            )
        ]
    )
    assert "2000" in text and "999777" not in text
    assert len(onec_parts(history)) == 2


async def test_tools_disabled_and_live_not_available(monkeypatch):
    assert "get_onec_retail_summary" not in create_runtime().tools.names
    monkeypatch.setenv("ONEC_ENABLED", "true")
    monkeypatch.setenv("ONEC_MODE", "live")
    tools = {t.name: t.function for t in create_runtime().tools.definitions}
    assert not tools["get_onec_status"]()["retail_live_available"]
    from datetime import date

    with pytest.raises(ValueError):
        await tools["get_onec_retail_summary"](date(2026, 11, 30))


def test_streamlit_canonical_chat(runtime, monkeypatch):
    monkeypatch.setattr("src.llm.OpenAIChatModel", lambda *a, **k: model())
    app = AppTest.from_file(
        Path(__file__).resolve().parents[2] / "src/main.py", default_timeout=20
    ).run()
    app.chat_input[0].set_value("Сводка розницы 1С за 2026-11-30").run()
    assert not app.exception
    assert "1600.10" in app.session_state.messages[-1]["content"]
    assert "999777" not in app.session_state.messages[-1]["content"]
    assert app.session_state.messages[-1]["model_draft"]
    app.run()
    assert not app.exception
