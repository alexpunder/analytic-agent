"""OR-007: общий вход из карточки и чата, сохранение и смена demo-поставщика."""

import asyncio
import json
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from streamlit.testing.v1 import AppTest

from src.agent.runtime import create_runtime
from src.reports.owners import mock as providers
from src.reports.owners import service as pipeline
from src.reports.owners.adapters import input_metric
from src.reports.owners.constants import SectionId
from src.reports.owners.grounding import owner_parts
from src.reports.owners.inputs import ChannelInput
from src.reports.owners.models import OwnerReportRequest, ProviderResult, SourceBinding
from src.reports.owners.providers import selected_period, source_ref
from src.reports.owners.summary import OwnerReportView
from src.ui.owner_reports import PAGE, QUERY_KEY

APP = Path(__file__).resolve().parents[1] / "src/main.py"


@pytest.fixture
def offline_reports(monkeypatch):
    async def forbidden(*args, **kwargs):
        pytest.fail("Запрос к реальному HTTP-транспорту")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    monkeypatch.setenv("AGENT_OWNER_REPORTS_ENABLED", "true")
    monkeypatch.setenv("WB_ENABLED", "true")
    monkeypatch.setenv("ONEC_ENABLED", "true")
    return create_runtime().owner_reports


def _button(app, label):
    return next(button for button in app.button if button.label == label)


def test_task_chat_and_new_session_use_one_saved_report(offline_reports, monkeypatch):
    loads, model_calls = [], []
    load = pipeline.load_demo_inputs

    async def observed(*args, **kwargs):
        loads.append(args[0].request)
        return await load(*args, **kwargs)

    async def model(messages, info):
        model_calls.append(True)
        parts = owner_parts(messages)
        if not parts:
            yield {
                0: DeltaToolCall(
                    name="create_owner_report",
                    json_args='{"week_start":"2026-11-30"}',
                    tool_call_id="owner-e2e",
                )
            }
        else:
            result = OwnerReportView.model_validate(parts[-1].content)
            assert result.run.status == "ready"
            yield json.dumps({"fact_ids": [result.facts[0].id]})

    monkeypatch.setattr(pipeline, "load_demo_inputs", observed)
    monkeypatch.setattr(
        "src.llm.OpenAIChatModel", lambda *a, **k: FunctionModel(stream_function=model)
    )
    app = AppTest.from_file(APP, default_timeout=25).run()
    assert not app.exception and not loads and not model_calls
    app.date_input[0].set_value(None)
    _button(app, "Сформировать отчёт").click().run()
    assert any("Укажите понедельник" in note.value for note in app.warning)
    assert not loads

    app.date_input[0].set_value(OwnerReportRequest(week_start="2026-11-30").week_start)
    _button(app, "Сформировать отчёт").click().run()
    assert not app.exception and app.sidebar.radio[0].value == PAGE
    report_id = app.query_params[QUERY_KEY]

    async def await_ready():
        async with asyncio.timeout(12):
            while (await offline_reports.status(report_id)).status == "running":
                await asyncio.sleep(0.05)
        return await offline_reports.get(report_id)

    initial = asyncio.run(await_ready())
    assert initial and initial.revision == 1 and initial.data_status == "partial"
    app.run()
    assert len(app.tabs) == 7 and len(loads) == 1 and not model_calls

    app.sidebar.radio[0].set_value("Чат").run()
    app.chat_input[0].set_value(
        "Сформируй отчёт руководителю за неделю с 2026-11-30"
    ).run()
    assert not app.exception
    saved_chat = app.session_state.messages[-1]
    assert saved_chat["owner_report_id"] == report_id
    assert saved_chat["grounding"]["fact_count"] == 1
    assert "Данные частичные" in saved_chat["content"]
    _button(app, "Открыть отчёт руководителя").click().run()
    assert not app.exception and len(app.tabs) == 7
    assert app.query_params[QUERY_KEY] == report_id
    assert len(loads) == 1 and len(model_calls) == 2
    with closing(sqlite3.connect(offline_reports.store.path)) as db:
        rows = db.execute(
            "SELECT invocation FROM owners_report_invocations WHERE run_id=?",
            (report_id,),
        ).fetchall()
        assert {json.loads(row[0])["origin"] for row in rows} == {"tool", "task_card"}
        assert db.execute("SELECT COUNT(*) FROM owners_report_runs").fetchone() == (1,)

    def forbidden(*args, **kwargs):
        pytest.fail("Повторное открытие обратилось к модели или сборке")

    monkeypatch.setattr("src.llm.OpenAIChatModel", forbidden)
    monkeypatch.setattr(pipeline, "load_demo_inputs", forbidden)
    monkeypatch.setattr(pipeline, "build_owner_report", forbidden)
    fresh = AppTest.from_file(APP, default_timeout=25)
    fresh.query_params[QUERY_KEY] = report_id
    fresh.run().run()
    assert not fresh.exception and len(fresh.tabs) == 7 and fresh.get("plotly_chart")
    assert asyncio.run(offline_reports.get(report_id)) == initial


def test_report_link_starts_pinned_chat_and_restores_context(
    offline_reports, monkeypatch
):
    async def create():
        initial = await offline_reports.create(
            OwnerReportRequest(week_start="2026-11-30")
        )
        updated = await offline_reports.refresh(initial.id)
        assert updated.status == "ready" and updated.id != initial.id
        return initial.id

    report_id = asyncio.run(create())

    def forbidden(*args, **kwargs):
        pytest.fail("Обсуждение должно читать снимок, а не собирать новый")

    monkeypatch.setattr(pipeline, "load_demo_inputs", forbidden)

    async def model(messages, info):
        assert {tool.name for tool in info.function_tools} == {"get_report_facts"}
        if not (parts := owner_parts(messages[-1:])):
            filters = {"section": "retail", "metric": "average_check"}
            if owner_parts(messages[:-1]):
                filters["dimension"] = "retail"
            yield {
                0: DeltaToolCall(
                    name="get_report_facts",
                    json_args=json.dumps(filters),
                    tool_call_id="pinned-owner",
                )
            }
        else:
            result = OwnerReportView.model_validate(parts[-1].content)
            assert result.run.id == report_id and result.run.revision == 1
            assert all("Средний чек" in fact.text for fact in result.facts)
            yield json.dumps({"fact_ids": [result.facts[0].id]})

    monkeypatch.setattr(
        "src.llm.OpenAIChatModel", lambda *a, **k: FunctionModel(stream_function=model)
    )
    app = AppTest.from_file(APP, default_timeout=25)
    app.query_params[QUERY_KEY] = report_id
    app.run()
    _button(app, "Задать вопрос об отчёте").click().run()
    assert app.title[0].value == "Обсуждение отчёта"
    app.chat_input[0].set_value("Какой был средний чек?").run()
    assert not app.exception
    answer = app.session_state.messages[-1]
    assert answer["owner_report_id"] == report_id
    assert "Средний чек" in answer["content"] and "версия 1" in answer["content"]
    conversation_id = app.session_state.conversation_id
    fresh = AppTest.from_file(APP, default_timeout=25).run()
    fresh.selectbox(key="saved_conversation").set_value(conversation_id).run()
    _button(fresh, "Открыть диалог").click().run()
    assert fresh.title[0].value == "Обсуждение отчёта"
    fresh.chat_input[0].set_value("Уточни средний чек").run()
    assert not fresh.exception
    assert fresh.session_state.messages[-1]["owner_report_id"] == report_id


def test_replace_ozon_stub_with_normalized_http_provider(offline_reports, monkeypatch):
    periods = []
    base_stub = providers.DemoChannelStub

    class HttpOzon(base_stub):
        @staticmethod
        def binding_for(domain):
            if domain != "ozon":
                return base_stub.binding_for(domain)
            return SourceBinding(
                key="ozon_stub",
                provider="contract-http",
                scope_id="test-ozon-http",
                mode="mock",
                domain="ozon",
            )

        async def load(self, context):
            if self.domain != "ozon":
                return await super().load(context)
            period = selected_period(context, self.role)
            values = {
                "current": ("1500.03", 3, "500.01"),
                "previous": ("1000.00", 2, "500.00"),
                "year_ago": ("800.00", 2, "400.00"),
            }
            revenue, units, price = values[self.role]
            row = ChannelInput(
                domain="ozon",
                period=period,
                metrics=(
                    input_metric("revenue", revenue),
                    input_metric("orders_units", 4),
                    input_metric("realized_units", units),
                    input_metric("average_price", price),
                ),
                native_event_ids=("demo-sale", "demo-return"),
            )

            def response(request):
                assert request.url.params["week_start"] == period.start.isoformat()
                periods.append(period.start)
                return httpx.Response(200, json=row.model_dump(mode="json"))

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(response)
            ) as http:
                body = await http.get(
                    "https://normalized.example.test/ozon",
                    params={"week_start": period.start.isoformat()},
                )
                body.raise_for_status()
            return ProviderResult[ChannelInput](
                data=ChannelInput.model_validate_json(body.content),
                source=source_ref(
                    context,
                    self.binding_for("ozon").key,
                    period,
                    now=self.now,
                    version="contract-http-v1",
                    status="complete",
                    origin="computed_from_mock",
                    snapshot_id=f"ozon-http-{period.start}",
                ),
            )

    monkeypatch.setattr(providers, "DemoChannelStub", HttpOzon)

    async def build():
        run = await offline_reports.create(OwnerReportRequest(week_start="2026-11-30"))
        assert run.status == "ready"
        return await offline_reports.get(run.id)

    snapshot = asyncio.run(build())
    assert len(periods) == 3 and snapshot.data_status == "partial"
    source = next(
        s for s in snapshot.sources if s.snapshot_id == "ozon-http-2026-11-30"
    )
    assert (
        source.scope_id == "test-ozon-http"
        and source.methodology_version == "contract-http-v1"
    )
    summary = next(
        section for section in snapshot.sections if section.id == SectionId.SUMMARY
    )
    revenue = next(
        s.current
        for s in summary.metric_series()
        if s.current.definition_id == "revenue"
    )
    assert revenue.value == Decimal("11000.13")
    assert source.id in revenue.source_refs
    market = next(
        section for section in snapshot.sections if section.id == SectionId.MARKETPLACES
    )
    ozon_row = next(row for row in market.payload.rows if row.channel == "ozon")
    assert next(
        s.current for s in ozon_row.series if s.current.definition_id == "revenue"
    ).value == Decimal("1500.03")
    screen = AppTest.from_file(APP, default_timeout=25)
    screen.query_params[QUERY_KEY] = snapshot.id
    screen.run()
    assert not screen.exception and len(screen.tabs) == 7
    assert any(metric.value == "11 000,13 ₽" for metric in screen.metric)
    assert len(periods) == 3
