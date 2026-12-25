"""Рабочие схемы, навыки и границы доступа ассистента."""

import pytest

from src.agent.runtime import create_runtime
from src.tools.working_owners import working_chat_tools


@pytest.mark.anyio
async def test_working_capabilities_match_published_schemas():
    runtime = create_runtime()
    tools = working_chat_tools(runtime)
    defs = {item.name: item.function for item in tools.definitions}
    assert not any(
        name.startswith(("get_wb", "get_onec", "search_memory")) for name in defs
    )
    assert defs["get_capabilities"]()["tools"] == tools.names
    for skill in defs["list_skills"]():
        assert not defs["read_skill"](skill.name).unavailable_tools
    published = {
        t.name: t.function_schema.json_schema["properties"] for t in tools.agent_tools()
    }
    assert set(published) == set(tools.names)
    assert "refresh" in published["create_owner_report"]
    assert "selection" in published["get_owner_report"]


@pytest.mark.anyio
async def test_rank_and_ambiguous_article(tmp_path, monkeypatch):
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock

    from src.reports.assortment import Catalog, Product, save_version
    from src.reports.owners.hybrid import hybrid_archive
    from src.reports.owners.models import ReportRunRef, WeekPeriod
    from src.tools.products import matching_products, product_facts

    store = hybrid_archive(tmp_path / "db", "x")
    run = ReportRunRef(
        id="one",
        revision=1,
        status="ready",
        data_status="partial",
        mode="hybrid",
        period=WeekPeriod(start="2025-12-01", end="2025-12-07"),
    )
    for name in ("get", "status"):
        monkeypatch.setattr(store, name, AsyncMock(return_value=run))
    rows = tuple(
        Product(
            label=f"Чай {i}",
            article=str(i),
            key=str(i),
            units=i,
            channel="wb",
            revenue=100 - i,
            cost=20 if i else None,
        )
        for i in range(7)
    )
    catalog = Catalog(id="v1", report_id="one", captured=datetime.now(UTC), rows=rows)
    await save_version(store, "one", "catalog", "", catalog)

    async def ask(action, q=None, **kwargs):
        return await product_facts(
            store, "one", q, "wb", "product", 4, action, **kwargs
        )

    top = await ask("rank", sort_by="units", limit=5)
    assert len(top.facts) == 5 and "Чай 6" in top.facts[0].text
    low = await ask("rank", margin_below=80)
    assert (
        len(low.facts) == 6
        and "ниже 80" in low.notice
        and "Чай 0" not in str(low.facts)
    )
    assert not (await ask("rank", margin_below=70)).facts
    bottom = await ask("rank", sort_by="margin_percent", direction="asc")
    assert len(bottom.facts) == 6 and "Исключено" in bottom.notice
    assert "Уточните" in (await ask("match", "Чай")).notice
    action = (await ask("pdf", "1")).product_action
    from src.tools.products import selected_products

    await save_version(
        store,
        "one",
        "catalog",
        "",
        catalog.model_copy(update={"id": "new", "rows": ()}),
    )
    _, original, selected = await selected_products(store, "one", action)
    assert original.id == catalog.id and selected == [rows[1]]
    assert action.catalog_id == catalog.id
    assert matching_products(catalog, action.query, action.channel, action.level) == [
        rows[1]
    ]


@pytest.mark.anyio
async def test_explanation_keeps_original_projection_version(tmp_path):
    from pydantic_ai.messages import ModelRequest, ToolReturnPart

    from src.analytics.sales_projection import Projection
    from src.reports.assortment import save_version
    from src.reports.owners.focus import forecast_focus
    from src.reports.owners.hybrid import hybrid_archive
    from src.reports.owners.models import ReportRunRef, WeekPeriod
    from src.tools.products import archived_projection, projection_facts

    store = hybrid_archive(tmp_path / "db", "x")
    run = ReportRunRef(
        id="one",
        revision=1,
        status="ready",
        data_status="partial",
        mode="hybrid",
        period=WeekPeriod(start="2025-12-01", end="2025-12-07"),
    )
    value = Projection(
        id="original",
        catalog_id="c",
        report_id="one",
        key="key",
        channel="wb",
        label="WB",
        level="channel",
        horizon=1,
        captured="2025-12-08T00:00:00Z",
        cutoff="2025-12-08",
        method=None,
        history={},
        scores=(),
        predictions={},
        issues=("Недостаточно данных",),
    )
    for ident in ("original", "later"):
        await save_version(
            store, "one", "forecast", "c/key", value.model_copy(update={"id": ident})
        )
    view = projection_facts(run, value)
    history = [
        ModelRequest(
            parts=[ToolReturnPart("analyze_products", view.model_dump(mode="json"))]
        )
    ]
    ref = forecast_focus(history, "one")
    assert ref.id == "original"
    assert not forecast_focus(history, "other")
    assert "Недостаточно" in view.notice
    assert await archived_projection(store, "one", ref) == value
    assert await archived_projection(store, "other", ref) is None


@pytest.mark.anyio
async def test_planning_requires_confirmed_unique_products(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from src.reports.assortment import Product
    from src.tools.registry import ToolRegistry
    from src.tools.working_plan import PlanItem, register_working_plan

    app = create_runtime().settings
    row = Product(label="Чай", article="A", channel="wb", key="A", revenue=10)
    catalog = SimpleNamespace(report_id="r", rows=[row], incomplete=[])
    store = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(id="r")))
    monkeypatch.setattr(
        "src.tools.working_plan.latest", AsyncMock(return_value=catalog)
    )
    create = AsyncMock()
    monkeypatch.setattr("src.tools.working_plan.create_product_plan", create)
    reg = ToolRegistry()
    register_working_plan(reg, app, store, "r", None)
    tool = reg.definitions[0].function
    item = PlanItem(channel="wb", query="A")
    assert "прогноз" in (await tool()).notice
    assert "повторяется" in (await tool(items=[item, item])).notice
    assert "Уточните" in (await tool(items=[PlanItem(channel="wb", query="Ча")])).notice
    catalog.incomplete = ["wb"]
    assert "сверки" in (await tool(items=[item])).notice
    create.assert_not_awaited()

    from datetime import date

    from src.reports.owners.models import ReportRunRef, WeekPeriod

    run = ReportRunRef(
        id="r",
        revision=1,
        status="ready",
        data_status="partial",
        mode="hybrid",
        period=WeekPeriod(start="2025-12-01", end="2025-12-07"),
    )
    catalog.incomplete = []
    monkeypatch.setattr("src.tools.working_plan.link_for", AsyncMock(return_value=True))
    monkeypatch.setattr(
        "src.tools.working_plan.review_flags", lambda _: ("Проверить срок",)
    )
    monkeypatch.setattr("src.tools.working_plan.snapshot_ref", lambda _: run)
    from decimal import Decimal

    plan = SimpleNamespace(
        id="plan",
        rows=[
            SimpleNamespace(
                week=date(2025, 12, 8),
                key="a",
                role=role,
                quantity=3,
                issues=(),
                demand=Decimal("5"),
                opening=2,
                receipts=0,
                shortage=3,
                requirements=(),
                timing=None,
                order_by=None,
            )
            for role in ("manufacture", "purchase")
        ],
        items={"a": SimpleNamespace(label="Товар", unit="шт.")},
    )
    create.return_value = SimpleNamespace(plan=plan)
    answer = await tool(items=[item])
    assert len(answer.facts) == 3 and "Проверить срок" in answer.notice
    assert "Выпуск" in answer.facts[1].text and "закупке" in answer.facts[2].text
    assert "потребность 5 шт." in answer.facts[2].text
    assert "за весь план" in answer.facts[0].text and answer.facts[0].source_refs == (
        "plan",
    )
    create.assert_awaited_once()


@pytest.mark.anyio
async def test_repeated_operation_is_scoped_to_one_agent_turn():
    from src.tools.registry import ToolRegistry

    calls = []

    async def collect(day: int = 1):
        calls.append(day)
        return len(calls)

    tools = ToolRegistry()
    tools.register(collect, sequential=True, creates_local_snapshot=True)
    invoke = tools.agent_tools(reuse_results=True)[0].function
    assert await invoke() == await invoke(day=1) == 1
    assert await invoke(day=2) == 2
    assert await tools.agent_tools(reuse_results=True)[0].function() == 3
    assert calls == [1, 2, 1]


@pytest.mark.anyio
async def test_ambiguity_stops_even_a_second_call_with_a_guessed_sku():
    from src.reports.owners.summary import OwnerReportView
    from src.tools.registry import ToolRegistry

    trace = []

    async def lookup(article: str):
        trace.append(article)
        return OwnerReportView(
            notice="Уточните один товар", clarification_required=True
        )

    registry = ToolRegistry()
    registry.register(lookup, sequential=True, creates_local_snapshot=True)
    invoke = registry.agent_tools(reuse_results=True)[0].function
    assert (await invoke("Чай")).clarification_required
    assert (await invoke("Чай 0")).clarification_required
    assert trace == ["Чай"]


@pytest.mark.anyio
async def test_synthetic_yoy_matches_explicit_dates():
    from datetime import date

    from scripts.desktop_cases import synthetic

    with synthetic():
        tools = working_chat_tools(create_runtime())
        compare = next(
            d.function for d in tools.definitions if d.name == "compare_revenue"
        )
        embedded = await compare(
            kind="month", start=date(2026, 11, 1), baseline="year_ago"
        )
        explicit = await compare(
            kind="month", start=date(2026, 11, 1), reference_start=date(2025, 11, 1)
        )
        assert embedded.facts[0].text == explicit.facts[0].text
        assert "400 → 300" in explicit.facts[0].text
