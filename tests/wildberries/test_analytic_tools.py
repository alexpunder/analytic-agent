"""Контракты новых инструментов, товарные расчёты и безопасные UI-метаданные."""

import json
from copy import deepcopy
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from fastmcp import Client
from pydantic_ai import Agent
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import FunctionModel
from streamlit.testing.v1 import AppTest

from src.agent.runtime import create_runtime
from src.analytics.wb_views import (
    WBProductView,
    WBRunSelection,
    WBSummaryView,
    summary_view,
)
from src.integrations.wildberries import products as products_module
from src.integrations.wildberries import summary as summary_module
from src.integrations.wildberries.models import WBDataset, WBRequest
from src.integrations.wildberries.products import ProductAccumulator, WBProductService
from src.integrations.wildberries.summary import WBWeeklySummaryService
from src.mcp.server import create_server
from src.ui.analytics import collect_wb_results

pytestmark = pytest.mark.anyio
START = date(2026, 11, 30)


@pytest.fixture(autouse=True)
def freeze_today(monkeypatch):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 10, tzinfo=UTC)

    monkeypatch.setattr(products_module, "datetime", FixedDatetime)
    monkeypatch.setattr(summary_module, "datetime", FixedDatetime)


@pytest.fixture
def runtime(monkeypatch, wb_settings):
    monkeypatch.setenv("WB_ENABLED", "true")
    monkeypatch.setenv("WB_MOCK_SCENARIO", "normal")
    monkeypatch.setenv("WB_PAGE_SIZE", "2")
    monkeypatch.setenv("WB_MAX_PAGES", "100")
    monkeypatch.setenv("WB_DB_PATH", str(wb_settings.db_path))
    return create_runtime()


@pytest.fixture
async def calculated(wb_service):
    return await WBWeeklySummaryService(wb_service).collect(START)


@pytest.fixture
def product_service(wb_service):
    return WBProductService(WBWeeklySummaryService(wb_service))


@pytest.fixture
def replace_finance(wb_service, demo):
    async def replace(rows, selection):
        run_id = str(uuid4())
        query = WBRequest(kind="finance", start="2026-11-23", end="2026-12-06")
        await wb_service.store.start(
            run_id,
            "mock",
            query.model_dump(mode="json") | {"mock_coverage": demo["period"]},
        )
        await wb_service.store.page(run_id, 1, json.dumps(rows, ensure_ascii=False))
        data = WBDataset(
            run_id=run_id,
            dataset_id=run_id,
            kind="finance",
            mode="mock",
            account_id="test-account",
            period=query,
            status="complete",
            rows=len(rows),
            pages=1,
        )
        await wb_service.store.finish(run_id, "complete", data.model_dump_json())
        current = selection.current.model_copy(update={"finance": run_id})
        previous = selection.previous.model_copy(update={"finance": run_id})
        return WBRunSelection(current=current, previous=previous)

    return replace


async def test_compact_summary_has_values_and_reusable_source_ids(calculated):
    view = summary_view(calculated)
    assert len(view.metrics) == 13
    revenue = next(m for m in view.metrics if m.id == "revenue_before_spp")
    assert revenue.current.value == Decimal("1500.00")
    assert revenue.previous.value == Decimal("3500.00")
    assert revenue.wow.absolute == Decimal("-2000.00")
    assert revenue.wow.percent == Decimal("-57.14")
    assert view.mode == "mock"
    assert view.sources.current.finance == view.sources.previous.finance
    assert len(view.source_details) == 3
    assert len(view.warnings) <= 12
    assert len(view.expense_examples) <= 10
    body = view.model_dump_json()
    assert "exact_value" not in body
    assert len(body) < 18000
    assert "retailAmount" not in body


async def test_product_values_and_top_limit(product_service, calculated, monkeypatch):
    view = summary_view(calculated)

    async def forbidden(*args, **kwargs):
        pytest.fail("Товарная детализация не должна вызывать загрузчик")

    monkeypatch.setattr(product_service.summary.source, "load", forbidden)
    result = await product_service.from_saved(START, view.sources, limit=1)
    assert result.ranking_complete
    assert result.currency == "RUB"
    assert result.total_products_observed == 2
    assert result.products_truncated
    top = result.products[0]
    assert top.nm_id == 1002
    assert top.revenue_before_spp.value == Decimal("1500.00")
    assert top.previous_revenue.value == Decimal("1500.00")
    assert top.revenue_change.absolute == 0
    assert len(result.model_dump_json()) < 12000
    assert result.unallocated_financial_rows > 0
    assert result.unallocated_expense_examples


async def test_requested_sku_is_identified_without_name_match(
    product_service, calculated
):
    result = await product_service.from_saved(
        START, summary_view(calculated).sources, nm_id=1001
    )
    assert len(result.products) == 1
    row = result.products[0]
    assert row.label == "WB nmId 1001"
    assert row.revenue_before_spp.value == 0
    assert row.previous_revenue.value == 2000
    assert row.revenue_change.absolute == -2000
    assert row.average_realized_price.value is None


async def test_unknown_product_is_not_invented(product_service, calculated):
    result = await product_service.from_saved(
        START, summary_view(calculated).sources, nm_id=99999
    )
    assert result.products == []
    assert result.ranking_reason == "product_not_observed"


async def test_unallocated_trade_revenue_prevents_complete_ranking(
    product_service, calculated, replace_finance, demo
):
    rows = deepcopy(demo["datasets"]["finance"])
    rows[3]["nmId"] = 0
    sources = await replace_finance(rows, summary_view(calculated).sources)
    result = await product_service.from_saved(START, sources)
    assert not result.ranking_complete
    assert result.status == "partial"


async def test_multiple_currencies_require_selection(
    product_service, calculated, replace_finance, demo
):
    rows = deepcopy(demo["datasets"]["finance"])
    rows[4]["currency"] = "BYN"
    sources = await replace_finance(rows, summary_view(calculated).sources)
    result = await product_service.from_saved(START, sources)
    assert result.products == []
    assert result.ranking_reason == "currency_required"
    assert result.available_currencies == ["BYN", "RUB"]
    chosen = await product_service.from_saved(START, sources, currency="BYN")
    assert chosen.products[0].nm_id == 1002
    assert chosen.products[0].revenue_before_spp.value == 1500


async def test_unknown_operation_does_not_produce_definite_top(
    product_service, calculated, replace_finance, demo
):
    rows = deepcopy(demo["datasets"]["finance"])
    rows[4]["sellerOperName"] = "Новая операция"
    sources = await replace_finance(rows, summary_view(calculated).sources)
    result = await product_service.from_saved(START, sources)
    assert not result.ranking_complete
    assert [p.nm_id for p in result.products] == [1001, 1002]
    assert result.products[1].revenue_before_spp.value is None


async def test_conflicting_duplicates_invalidate_child_metrics(
    product_service, calculated, replace_finance, demo
):
    rows = deepcopy(demo["datasets"]["finance"])
    rows.append(rows[4] | {"retailPriceWithDisc": "9999"})
    sources = await replace_finance(rows, summary_view(calculated).sources)
    result = await product_service.from_saved(START, sources)
    assert not result.ranking_complete
    assert all(p.revenue_before_spp.value is None for p in result.products)


async def test_product_catalog_limit_is_explicit(demo):
    from src.analytics.wb_weekly import iso_week_period

    acc = ProductAccumulator(
        "finance", iso_week_period(START, as_of=date(2026, 12, 10))
    )
    row = demo["datasets"]["finance"][3]
    acc.add([row | {"nmId": i + 1, "rrdId": i + 1} for i in range(2001)])
    assert len(acc.products) == 2000
    assert "product_limit_exceeded" in acc.problems


async def test_schemas_publish_new_constraints_and_descriptions(runtime):
    tools = {t.name: t for t in runtime.tools.agent_tools()}
    async with Client(create_server(runtime)) as client:
        published = {t.name: t for t in await client.list_tools()}
    assert set(published) == set(tools)
    for name in (
        "get_wb_summary",
        "get_wb_product_breakdown",
        "get_wb_metric_definition",
    ):
        assert published[name].annotations.read_only_hint
        assert published[name].output_schema
        direct = tools[name]
        assert direct.description and published[name].description
        for schema in (
            direct.function_schema.json_schema,
            published[name].input_schema,
        ):
            assert all(p.get("description") for p in schema["properties"].values())
        if name != "get_wb_metric_definition":
            assert direct.sequential
            assert "status" in direct.description
            assert "mode" in published[name].description
    fields = tools["get_wb_product_breakdown"].function_schema.json_schema["properties"]
    assert fields["limit"]["minimum"] == 1
    assert fields["limit"]["maximum"] == 10


async def test_mcp_summary_product_and_validation(runtime, install_transport):
    requests = install_transport()
    async with Client(create_server(runtime)) as client:
        result = await client.call_tool("get_wb_summary", {"week_start": "2026-11-30"})
        assert not result.is_error
        data = result.structured_content
        assert data["status"] == "complete"
        count = len(requests)
        repeated = await client.call_tool(
            "get_wb_summary", {"week_start": "2026-11-30", "sources": data["sources"]}
        )
        assert repeated.structured_content["sources"] == data["sources"]
        products = await client.call_tool(
            "get_wb_product_breakdown",
            {"week_start": "2026-11-30", "sources": data["sources"], "limit": 1},
        )
        assert products.structured_content["products"][0]["nm_id"] == 1002
        assert len(requests) == count
        for args in (
            {"week_start": "2026-11-30", "sources": data["sources"], "limit": 11},
            {"week_start": "2026-11-30", "sources": data["sources"], "nm_id": -1},
            {
                "week_start": "2026-11-30",
                "sources": {"current": {"finance": "invented"}},
            },
        ):
            failed = await client.call_tool(
                "get_wb_product_breakdown", args, raise_on_error=False
            )
            assert failed.is_error
        assert len(requests) == count
        definition = await client.call_tool(
            "get_wb_metric_definition", {"metric_id": "revenue_before_spp"}
        )
        assert "retailPriceWithDisc" in str(definition)


async def test_agent_chains_summary_and_product_without_reload(
    runtime, install_transport
):
    requests = install_transport()
    counts = []

    def respond(messages, info):
        returned = [
            p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)
        ]
        if not returned:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        "get_wb_summary", {"week_start": "2026-11-30"}, "summary"
                    )
                ]
            )
        if len(returned) == 1:
            view = returned[0].content
            assert isinstance(view, WBSummaryView)
            counts.append(len(requests))
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        "get_wb_product_breakdown",
                        {
                            "week_start": "2026-11-30",
                            "sources": view.sources.model_dump(mode="json"),
                            "limit": 1,
                        },
                        "products",
                    )
                ]
            )
        assert isinstance(returned[-1].content, WBProductView)
        assert len(requests) == counts[0]
        return ModelResponse(
            parts=[TextPart("Демо: основная реализация у товара WB nmId 1002.")]
        )

    agent = Agent(FunctionModel(respond), tools=runtime.tools.agent_tools())
    result = await agent.run("Сводка и товары WB за неделю 30.11–06.12.2026")
    assert "1002" in result.output
    metadata = collect_wb_results(result.all_messages())
    assert {m["kind"] for m in metadata} == {"summary", "products"}
    assert all(m["mode"] == "mock" for m in metadata)
    assert all("metrics" not in m and "products" not in m for m in metadata)


async def test_ui_keeps_mock_and_partial_warnings_for_new_tools(calculated):
    view = summary_view(calculated)
    view.status = "partial"
    messages = [ModelRequest(parts=[ToolReturnPart("get_wb_summary", view, "summary")])]
    metadata = collect_wb_results(messages)
    script = """
import streamlit as st
from src.ui.analytics import render_wb_warnings, render_wb_details
render_wb_warnings(st.session_state['wb'])
render_wb_details(st.session_state['wb'])
"""
    app = AppTest.from_string(script)
    app.session_state["wb"] = metadata
    app.run()
    assert not app.exception
    assert len(app.warning) == 2
    assert len(app.expander) == 1


async def test_summary_projection_marks_currencies_and_expenses_truncated(calculated):
    current = calculated.current.model_copy(deep=True)
    base = current.finance["RUB"]
    current.finance = {
        f"C{i}": {
            name: value.model_copy(update={"currency": f"C{i}"})
            for name, value in base.items()
        }
        for i in range(5)
    }
    from src.analytics.wb_weekly import metric_value

    current.expense_groups = {
        "RUB": {
            json.dumps(["", f"group-{i}"]): {
                "storage": metric_value("storage", Decimal(i + 1), currency="RUB")
            }
            for i in range(20)
        }
    }
    projected = summary_view(calculated.model_copy(update={"current": current}))
    assert projected.currencies_truncated
    assert len(projected.metrics) <= 25
    assert len(projected.expense_examples) == 10
    assert projected.expenses_truncated


async def test_unknown_metric_returns_available_ids_not_exception(runtime):
    async with Client(create_server(runtime)) as client:
        result = await client.call_tool(
            "get_wb_metric_definition", {"metric_id": "invented_profit"}
        )
    assert not result.is_error
    assert result.structured_content["status"] == "not_found"
    assert result.structured_content["definition"] is None
    assert "revenue_before_spp" in result.structured_content["available_ids"]


async def test_product_without_current_finance_is_unknown_not_zero(
    product_service, calculated, replace_finance, demo
):
    rows = [
        r
        for r in demo["datasets"]["finance"]
        if not (r["reportId"] == 9002 and r["nmId"] == 1001)
    ]
    sources = await replace_finance(rows, summary_view(calculated).sources)
    result = await product_service.from_saved(START, sources, nm_id=1001)
    assert result.products[0].revenue_before_spp.value is None
    assert result.products[0].previous_revenue.value == 2000
    assert result.products[0].revenue_change.reason == "product_history_unavailable"


async def test_new_tools_cannot_read_other_owner_sources(wb_settings, calculated):
    from src.integrations.wildberries.service import WBService

    foreign = WBWeeklySummaryService(WBService(wb_settings, "foreign-owner"))
    selection = summary_view(calculated).sources
    detail = await WBProductService(foreign).from_saved(START, selection)
    assert detail.status == "unavailable"
    assert detail.products == []


async def test_new_tools_remain_disabled_by_default(monkeypatch):
    monkeypatch.setenv("WB_ENABLED", "false")
    names = set(create_runtime().tools.names)
    assert not names & {
        "get_wb_summary",
        "get_wb_product_breakdown",
        "get_wb_metric_definition",
    }


async def test_partial_summary_marks_each_unavailable_metric(runtime, monkeypatch):
    monkeypatch.setenv("WB_MOCK_SCENARIO", "forbidden")
    runtime = create_runtime()
    async with Client(create_server(runtime)) as client:
        result = await client.call_tool("get_wb_summary", {"week_start": "2026-11-30"})
    view = result.structured_content
    assert view["status"] == "unavailable"
    assert all(m["current"]["value"] is None for m in view["metrics"])


async def test_bad_week_and_contradictory_yoy_do_not_fetch(
    runtime, calculated, install_transport
):
    requests = install_transport()
    async with Client(create_server(runtime)) as client:
        for args in (
            {"week_start": "2026-12-01"},
            {
                "week_start": "2026-11-30",
                "sources": summary_view(calculated).sources.model_dump(mode="json"),
                "include_yoy": True,
            },
        ):
            result = await client.call_tool(
                "get_wb_summary", args, raise_on_error=False
            )
            assert result.is_error
    assert requests == []


async def test_streamlit_chat_streams_new_summary_and_reopens_without_reload(
    runtime, install_transport
):
    from pathlib import Path
    from unittest.mock import patch

    from pydantic_ai.models.function import DeltaToolCall

    requests = install_transport()

    async def generate(messages, info):
        returned = [
            p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)
        ]
        if not returned:
            yield {
                0: DeltaToolCall(
                    name="get_wb_summary",
                    json_args='{"week_start":"2026-11-30"}',
                    tool_call_id="wb-summary",
                )
            }
        else:
            assert isinstance(returned[-1].content, WBSummaryView)
            yield "Демонстрационная реализация до СПП: 1 500 ₽."

    app_path = Path(__file__).resolve().parents[2] / "src" / "main.py"
    with (
        patch("src.llm.create_runtime", return_value=runtime),
        patch(
            "src.llm.OpenAIChatModel",
            return_value=FunctionModel(stream_function=generate),
        ),
    ):
        app = AppTest.from_file(app_path).run(timeout=15)
        app.chat_input[0].set_value("Сводка WB за 30.11–06.12.2026").run(timeout=15)
        assert not app.exception
        assert not app.error
        assert app.warning
        assert app.session_state["messages"][-1]["wb_results"][0]["kind"] == "summary"
        count = len(requests)
        assert count > 0
        conversation_id = app.session_state["conversation_id"]
        restored = AppTest.from_file(app_path).run(timeout=15)
        restored.selectbox(key="saved_conversation").select(conversation_id).run(
            timeout=15
        )
        restored.button(key="open_conversation").click().run(timeout=15)
        assert not restored.exception
        assert restored.warning
        assert len(requests) == count
