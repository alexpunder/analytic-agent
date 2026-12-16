"""Графики — точные сохраняемые проекции tools, не результат парсинга текста LLM."""

import json
from datetime import date
from pathlib import Path

import httpx
import pytest
from pydantic_ai.messages import ModelRequest, ToolReturnPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from streamlit.testing.v1 import AppTest

from src.agent.runtime import create_runtime
from src.analytics.wb_views import summary_view
from src.integrations.onec.channels import ChannelService
from src.integrations.onec.config import OneCSettings
from src.integrations.onec.retail import RetailService
from src.integrations.wildberries.config import WBSettings
from src.integrations.wildberries.products import WBProductService
from src.integrations.wildberries.service import WBService
from src.integrations.wildberries.summary import WBWeeklySummaryService
from src.reports.chat_charts import ChatChart, collect_chat_charts
from src.tools.onec import retail_view


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    async def blocked(*args, **kwargs):
        raise AssertionError("Графики не должны обращаться к рабочей сети")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", blocked)


def returned(name, value):
    return [ModelRequest(parts=[ToolReturnPart(name, value, "test-chart")])]


@pytest.fixture
async def wb_view(tmp_path):
    settings = WBSettings(
        _env_file=None, enabled=True, mode="mock", db_path=tmp_path / "wb.sqlite3"
    )
    result = await WBWeeklySummaryService(WBService(settings, "test-owner")).collect(
        date(2026, 11, 30)
    )
    return summary_view(result)


@pytest.mark.anyio
async def test_wb_summary_chart_is_exact_and_partial_points_are_not_drawn(wb_view):
    original = wb_view.model_dump_json()
    cards, _ = collect_chat_charts(returned("get_wb_summary", wb_view))
    card = ChatChart.model_validate(cards[0])
    metric = next(
        m
        for m in wb_view.metrics
        if m.id == "revenue_before_spp" and m.currency == card.chart.currency
    )
    assert (
        next(p.value for p in card.chart.points if p.period == "Текущая неделя")
        == metric.current.value
    )
    assert wb_view.model_dump_json() == original
    assert card.source_refs and card.mode == "mock"
    wb_view.status = "partial"
    metric.current.status = "partial"
    metric.current.value = 999777
    cards, _ = collect_chat_charts(returned("get_wb_summary", wb_view))
    assert cards[0]["status"] == "partial"
    assert "999777" not in json.dumps(cards)


@pytest.mark.anyio
async def test_onec_details_unknown_and_card_limit(tmp_path):
    settings = OneCSettings(
        _env_file=None,
        enabled=True,
        mode="mock",
        database_id="demo",
        db_path=tmp_path / "onec.sqlite3",
    )
    retail = await RetailService(settings, "test-owner").collect(date(2026, 11, 30))
    view = retail_view(retail, details=True)
    cards, notes = collect_chat_charts(returned("get_onec_retail_details", view))
    assert not notes and cards[0]["horizontal"]
    assert cards[0]["source_refs"]["current"] == retail.current.source_id
    messages = []
    channels = ChannelService(settings, "test-owner")
    for channel in ("online", "wholesale", "golden_apple", "production"):
        result = await channels.collect(channel, date(2026, 11, 30))
        messages.extend(returned("get_onec_channel_summary", result))
    cards, notes = collect_chat_charts(messages)
    assert len(cards) == 3 and notes
    duplicate, _ = collect_chat_charts(messages[:1] * 2)
    assert len(duplicate) == 1
    missing = await channels.collect("online", date(2026, 12, 7))
    assert not collect_chat_charts(returned("get_onec_channel_summary", missing))[0]


@pytest.mark.anyio
async def test_product_and_production_charts_use_confirmed_values(
    wb_view, tmp_path, monkeypatch
):
    settings = WBSettings(
        _env_file=None, enabled=True, mode="mock", db_path=tmp_path / "wb.sqlite3"
    )
    products = await WBProductService(
        WBWeeklySummaryService(WBService(settings, "test-owner"))
    ).from_saved(date(2026, 11, 30), wb_view.sources, limit=5)
    cards, _ = collect_chat_charts(returned("get_wb_product_breakdown", products))
    assert cards and cards[0]["horizontal"]
    actual = ChatChart.model_validate(cards[0])
    values = {
        f"nmId {p.nm_id}": p.revenue_before_spp.value
        for p in products.products
        if p.revenue_before_spp.status == "available"
    }
    assert {p.label: p.value for p in actual.chart.points} == values
    onec = OneCSettings(
        _env_file=None,
        enabled=True,
        mode="mock",
        database_id="demo",
        db_path=tmp_path / "onec.sqlite3",
    )
    result = await ChannelService(onec, "test-owner").collect(
        "production", date(2026, 11, 30)
    )
    cards, _ = collect_chat_charts(returned("get_onec_channel_summary", result))
    points = ChatChart.model_validate(cards[0]).chart.points
    assert {p.label: p.value for p in points} == {
        "Свечи": 100,
        "Диффузоры": 50,
        "ГШБ": 25,
    }


def test_untrusted_or_text_only_content_does_not_create_charts():
    assert collect_chat_charts(returned("unknown", {"revenue": 999777})) == ([], [])
    cards, notes = collect_chat_charts(returned("get_wb_summary", "not-json"))
    assert not cards and notes


def test_chat_charts_survive_rerun_followup_and_sqlite_reopen(monkeypatch):
    monkeypatch.setenv("ONEC_ENABLED", "true")
    calls = []

    async def generate(messages, info):
        calls.append(True)
        # Каждый новый ход получает новый настоящий результат; первый запрос
        # и продолжение проверяют независимость ключей одинаковых визуализаций.
        last_request = messages[-1]
        if not any(isinstance(p, ToolReturnPart) for p in last_request.parts):
            yield {
                0: DeltaToolCall(
                    name="get_onec_retail_summary",
                    json_args='{"week_start":"2026-11-30"}',
                    tool_call_id=str(len(calls)),
                )
            }
        else:
            yield "Придуманная прибыль 999777"

    monkeypatch.setattr(
        "src.llm.OpenAIChatModel",
        lambda *a, **k: FunctionModel(stream_function=generate),
    )
    path = Path(__file__).resolve().parents[1] / "src/main.py"
    app = AppTest.from_file(path, default_timeout=20).run()
    app.chat_input[0].set_value("Сводка розницы 1С за неделю с 2026-11-30").run()
    assert not app.exception
    assert len(app.get("plotly_chart")) == 1
    first = app.session_state.messages[-1]
    assert first["charts"] and "999777" not in first["content"]
    count = len(calls)
    app.run()
    assert len(calls) == count and not app.exception
    app.chat_input[0].set_value("Повтори сводку за эту неделю").run()
    assert not app.exception and len(app.get("plotly_chart")) == 2

    # Открытие в новой UI-сессии не должно вызывать модель и интеграцию.
    def forbidden(*args, **kwargs):
        raise AssertionError("Открытие истории обратилось к модели/источнику")

    monkeypatch.setattr("src.llm.OpenAIChatModel", forbidden)
    monkeypatch.setattr(RetailService, "collect", forbidden)
    reopened = AppTest.from_file(path, default_timeout=20).run()
    choice = reopened.selectbox(key="saved_conversation")
    conversation_id = app.session_state.conversation_id
    choice.set_value(conversation_id).run()
    reopened.button(key="open_conversation").click().run()
    assert not reopened.exception and len(reopened.get("plotly_chart")) == 2
    assert reopened.session_state.messages[1]["charts"] == first["charts"]
    ids = [element.proto.id for element in reopened.get("plotly_chart")]
    assert len(set(ids)) == 2
    # Старые сообщения без графиков и повреждённый новый снимок не ломают историю.
    archived = [dict(message) for message in reopened.session_state.messages]
    archived[1].pop("charts")
    archived[-1]["charts"] = [{"schema_version": 999}]
    reopened.session_state.messages = archived
    reopened.run()
    assert not reopened.exception and not reopened.get("plotly_chart")
    reopened.session_state.messages = app.session_state.messages
    reopened.run()
    assert len(reopened.get("plotly_chart")) == 2
    next(b for b in reopened.button if b.label == "Новый диалог").click().run()
    assert not reopened.exception and not reopened.get("plotly_chart")
