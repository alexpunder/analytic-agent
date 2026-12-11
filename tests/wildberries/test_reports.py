"""Сохранённые версии WB: точность, изоляция и открытие без повторного сбора."""

from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from streamlit.testing.v1 import AppTest

from src.integrations.wildberries.summary import WBWeeklySummaryService
from src.reports.store import WBReportStore
from src.reports.wb import ChartPoint, ReportChart, WBReportService, report_charts
from src.ui.reports import chart_spec

pytestmark = pytest.mark.anyio
WEEK = date(2026, 11, 30)


@pytest.fixture
def report_service(wb_service):
    store = WBReportStore(
        wb_service.settings.database_path, "test-owner", "test-account", "mock"
    )
    return WBReportService(WBWeeklySummaryService(wb_service), store)


async def test_roundtrip_is_exact_and_opening_does_not_collect(
    report_service, monkeypatch
):
    report = await report_service.create(WEEK)
    assert report.revision == 1
    assert report.summary.mode == "mock"
    assert report.summary.sources.current.finance
    revenue = next(m for m in report.summary.metrics if m.id == "revenue_before_spp")
    assert revenue.current.value == Decimal("1500.00")
    assert "1 500,00" in report.markdown
    assert report.calculation.calculation_id == report.summary.calculation_id
    assert report.charts
    monkeypatch.setattr(
        report_service.summary,
        "collect",
        AsyncMock(side_effect=AssertionError("No collection on open")),
    )
    monkeypatch.setattr(
        report_service.summary.source,
        "load",
        AsyncMock(side_effect=AssertionError("No API on open")),
    )
    reopened = await report_service.store.get(report.report_id)
    assert reopened == report
    assert reopened.model_dump_json() == report.model_dump_json()
    assert (await report_service.store.recent())[0]["id"] == report.report_id


async def test_products_reuse_the_three_summary_loads(report_service, monkeypatch):
    load = AsyncMock(wraps=report_service.summary.source.load)
    monkeypatch.setattr(report_service.summary.source, "load", load)
    report = await report_service.create(WEEK)
    assert load.await_count == 3
    assert report.products
    assert report.products[0].sources == report.summary.sources


async def test_currencies_have_separate_chart_scales(report_service):
    report = await report_service.create(WEEK)
    view = report.summary.model_copy(deep=True)
    rub = next(m for m in view.metrics if m.id == "revenue_before_spp")
    usd = rub.model_copy(deep=True)
    usd.currency = "USD"
    view.metrics = [rub, usd]
    charts = report_charts(view, [])
    assert [c.currency for c in charts] == ["RUB", "USD"]
    assert all(len(c.points) == 2 for c in charts)


async def test_refresh_creates_new_sources_and_preserves_old_snapshot(report_service):
    first = await report_service.create(WEEK)
    before = (await report_service.store.get(first.report_id)).model_dump_json()
    second = await report_service.create(WEEK, parent_id=first.report_id)
    assert second.revision == 2 and second.parent_id == first.report_id
    assert second.summary.sources != first.summary.sources
    assert second.report_id != first.report_id
    assert (await report_service.store.get(first.report_id)).model_dump_json() == before
    assert len(await report_service.store.recent()) == 2
    with pytest.raises(ValueError, match="завершён"):
        await report_service.store.finish(first)


@pytest.mark.parametrize(
    "scope",
    [
        ("other", "test-account", "mock"),
        ("test-owner", "other", "mock"),
        ("test-owner", "test-account", "live"),
    ],
)
async def test_scope_isolates_reports_and_refresh(report_service, scope):
    report = await report_service.create(WEEK)
    other = WBReportStore(report_service.store.path, *scope)
    assert await other.get(report.report_id) is None
    assert await other.recent() == []
    service = WBReportService(report_service.summary, other)
    with pytest.raises(ValueError, match="недоступен"):
        await service.create(WEEK, parent_id=report.report_id)


async def test_invalid_parent_or_week_does_not_start_a_run(report_service):
    report = await report_service.create(WEEK)
    with pytest.raises(ValueError):
        await report_service.create(WEEK, include_yoy=True, parent_id=report.report_id)
    with pytest.raises(ValueError):
        await report_service.create(date(2026, 12, 1))
    assert len(await report_service.store.recent()) == 1


async def test_failed_and_interrupted_runs_are_recognizable(
    report_service, monkeypatch
):
    monkeypatch.setattr(
        report_service.summary,
        "collect",
        AsyncMock(side_effect=RuntimeError("SECRET external text")),
    )
    with pytest.raises(RuntimeError):
        await report_service.create(WEEK)
    rows = await report_service.store.recent()
    assert rows[0]["status"] == "failed"
    assert "SECRET" not in str(rows)
    assert await report_service.store.get(rows[0]["id"]) is None
    await report_service.store.start("interrupted", WEEK, False, None)
    reopened = WBReportStore(report_service.store.path, *report_service.store.scope)
    assert any(
        r["id"] == "interrupted" and r["status"] == "running"
        for r in await reopened.recent()
    )
    assert await reopened.get("interrupted") is None


async def test_forbidden_report_has_no_fabricated_chart_points(report_service):
    report_service.summary.source.settings.mock_scenario = "forbidden"
    report = await report_service.create(WEEK)
    assert report.summary.status == "unavailable"
    assert report.charts == []
    assert "нет подтверждённых данных" in report.markdown
    assert (await report_service.store.recent())[0]["status"] == "ready"
    assert (
        await report_service.store.get(report.report_id)
    ).summary.status == "unavailable"


async def test_chart_null_partial_and_zero_are_distinct(report_service):
    report = await report_service.create(WEEK)
    view = report.summary.model_copy(deep=True)
    for metric in view.metrics:
        metric.previous = None
        metric.year_ago = None
        metric.current.status = "partial"
        metric.current.value = Decimal("999999.99")
    assert report_charts(view, []) == []
    orders = next(m for m in view.metrics if m.id == "orders_units")
    orders.current.status = "available"
    orders.current.value = 0
    charts = report_charts(view, [])
    assert len(charts) == 1 and charts[0].points[0].value == 0
    assert charts[0].points[0].exact == "0"


def test_chart_float_conversion_is_display_only_and_currencies_do_not_mix():
    chart = ReportChart(
        title="Реализация",
        unit="money",
        currency="RUB",
        points=[
            ChartPoint(
                label="WB", period="Неделя", value=Decimal("0.10"), exact="0.10"
            ),
            ChartPoint(
                label="Huge",
                period="Неделя",
                value=Decimal("99999999999999999999999"),
                exact="99999999999999999999999",
            ),
        ],
    )
    spec = chart_spec(chart)
    assert spec["data"]["values"] == [
        {"label": "WB", "period": "Неделя", "value": 0.1, "exact": "0.10"}
    ]
    assert chart.points[0].value == Decimal("0.10")
    assert "RUB" in spec["encoding"]["y"]["title"]


async def test_disabled_integration_blocks_creation_but_allows_read(report_service):
    report = await report_service.create(WEEK)
    report_service.summary.source.settings.enabled = False
    with pytest.raises(ValueError, match="отключена"):
        await report_service.create(WEEK)
    assert await report_service.store.get(report.report_id) == report


async def test_streamlit_report_open_rerun_and_refresh(monkeypatch, wb_settings):
    monkeypatch.setenv("WB_ENABLED", "true")
    monkeypatch.setenv("WB_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("WB_DB_PATH", str(wb_settings.database_path))
    monkeypatch.setenv("WB_MOCK_SCENARIO", "normal")
    app_path = Path(__file__).resolve().parents[2] / "src" / "main.py"
    app = AppTest.from_file(app_path).run(timeout=20)
    app.radio(key="app_section").set_value("Отчёты WB").run(timeout=20)
    app.date_input(key="wb_report_week").set_value(WEEK)
    next(b for b in app.button if b.label == "Сформировать отчёт").click().run(
        timeout=30
    )
    assert not app.exception and not app.error
    store = WBReportStore(
        wb_settings.database_path, "test-owner", "test-account", "mock"
    )
    first = app.session_state["wb_open_report"]
    assert len(await store.recent()) == 1
    assert len(app.get("vega_lite_chart")) > 0
    with monkeypatch.context() as opening:
        opening.setattr(
            "src.integrations.wildberries.service.WBService.load",
            AsyncMock(side_effect=AssertionError("No source calls on rerun/open")),
        )
        app.run(timeout=20)
        app.button(key="wb_report_open").click().run(timeout=20)
        assert not app.exception and not app.error
        assert len(await store.recent()) == 1
        reopened = AppTest.from_file(app_path).run(timeout=20)
        reopened.radio(key="app_section").set_value("Отчёты WB").run(timeout=20)
        reopened.button(key="wb_report_open").click().run(timeout=20)
        assert reopened.session_state["wb_open_report"] == first
        assert not reopened.exception
    reopened.button(key="wb_report_refresh").click().run(timeout=30)
    assert not reopened.exception and not reopened.error
    assert reopened.session_state["wb_open_report"] != first
    assert len(await store.recent()) == 2
    assert await store.get(first) is not None
