"""Проверки полноты и границ недельного чтения без рабочей 1С."""

import asyncio
import json
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from fastmcp import Client
from pydantic import SecretStr, ValidationError
from pydantic_ai.messages import ModelRequest, ToolReturnPart
from streamlit.testing.v1 import AppTest

from scripts.reconcile_onec_odata_week import check as reconcile_cli
from src.agent.runtime import create_runtime
from src.analytics.onec_grounding import build_onec_answer, odata_report_id
from src.integrations.marketplaces.config import MarketplaceSettings
from src.integrations.onec.odata import (
    ASSEMBLY_PRODUCTS,
    ASSEMBLY_RESOURCE,
    DEMAND_UNIT_RESOURCE,
    ITEM_RESOURCE,
    ODATA_WEEK_TOOL,
    RECEIPTS,
    SALES_REGISTER,
    SALES_REGISTER_FIELDS,
    SHIPMENT_RESOURCE,
    STORE_RESOURCE,
    ODataIssue,
    ODataSettings,
    require_read_only,
)
from src.integrations.onec.odata_production import (
    AssemblySnapshot,
    ProductionProfile,
    read_assembly_count,
)
from src.integrations.onec.odata_products import ProductRank, WeeklyProducts
from src.integrations.onec.odata_shipments import (
    ShipmentProfile,
    ShipmentRule,
    ShipmentTotals,
    read_shipment_totals,
)
from src.integrations.onec.odata_week import (
    read_odata_report_snapshot,
    read_odata_week_audit,
    read_odata_week_snapshot,
)
from src.integrations.wildberries.config import WBSettings
from src.llm import ChatSettings, stream_reply
from src.mcp.server import create_server
from src.reports.onec_odata import (
    ODataWeekReports,
    ODataWeekResult,
    compare_retail_weeks,
    odata_report_scope_key,
    retail_drivers,
)
from src.reports.onec_odata_reconciliation import (
    ODataStoreControl,
    reconcile_odata_stores,
)
from src.reports.onec_odata_schedule import read_weekly_release, run_weekly_report
from src.reports.owners.constants import ChannelId, SectionId
from src.reports.owners.discussion import discussion_tools
from src.reports.owners.hybrid import HybridWeekService, hybrid_archive
from src.reports.owners.hybrid_sections import WeeklyObservation, build_hybrid_report
from src.reports.owners.models import DimensionRef, OwnerReportRequest, WeekPeriod
from src.reports.owners.pdf import _fonts, _production_table
from src.reports.owners.schedule import MOSCOW, WeeklyReportSchedule, plan_weekly_report
from src.reports.owners.workbooks import LaborHours, WeeklyWorkbookFiles, WorkbookFile
from src.storage.sqlite import SQLiteDatabase

pytestmark = pytest.mark.anyio
MONDAY = date(2026, 11, 30)
KEY = "10000000-0000-0000-0000-000000000001"
OTHER = "10000000-0000-0000-0000-000000000002"
EMPTY = "00000000-0000-0000-0000-000000000000"


@pytest.fixture
def settings():
    return ODataSettings(
        _env_file=None,
        enabled=True,
        web_url="https://onec.example.test/base/",
        username="read",
        password="demo",
    )


def _header():
    return {
        "Ref_Key": KEY,
        "Date": f"{MONDAY}T11:00:00",
        "Posted": True,
        "DeletionMark": False,
        "СуммаДокумента": "19.91",
        "ВалютаДокумента_Key": KEY,
        "СтруктурнаяЕдиница_Key": KEY,
    }


def _line():
    return {
        "Ref_Key": KEY,
        "LineNumber": "1",
        "Номенклатура_Key": KEY,
        "Количество": "1",
        "Сумма": "20.01",
        "Всего": "19.91",
        "СтруктурнаяЕдиница_Key": EMPTY,
    }


def _release_slot(hour: int, minute: int, second: int = 0):
    as_of = datetime.combine(
        MONDAY + timedelta(weeks=1), time(hour, minute, second), MOSCOW
    )
    return plan_weekly_report(as_of, WeeklyReportSchedule())


async def test_shipments_read_only_and_outside_scope_rows_are_rejected(settings):
    settings.pilot_week_start = MONDAY
    rule = ShipmentRule(
        domain="online",
        organization=KEY,
        buyers=(OTHER,),
        operation="ПродажаПокупателю",
    )
    period = WeekPeriod(start=MONDAY, end=MONDAY + timedelta(days=6))

    def handle(request, buyer=OTHER):
        assert request.method == "GET" and not request.content
        if request.url.path.rsplit("/", 1)[-1].startswith("Catalog_Валюты"):
            return httpx.Response(200, json={"Code": "643"})
        assert request.url.path.endswith(SHIPMENT_RESOURCE)
        scope = request.url.params["$filter"]
        assert f"Организация_Key eq guid'{KEY}'" in scope
        assert f"Контрагент_Key eq guid'{OTHER}'" in scope
        rows = (
            [
                {
                    "Ref_Key": KEY,
                    "Posted": True,
                    "DeletionMark": False,
                    "Date": f"{MONDAY}T11:00:00",
                    "СуммаДокумента": "19.91",
                    "ВалютаДокумента_Key": KEY,
                    "Организация_Key": KEY,
                    "Контрагент_Key": buyer,
                    "ВидОперации": "ПродажаПокупателю",
                }
            ]
            if f"Date ge datetime'{MONDAY}" in scope
            else []
        )
        return httpx.Response(200, json={"value": rows, "odata.count": len(rows)})

    totals = await read_shipment_totals(
        settings, period, rule, transport=httpx.MockTransport(handle)
    )
    assert totals.documents == totals.buyers == 1
    assert totals.amount == totals.average_document == Decimal("19.91")
    with pytest.raises(ODataIssue, match="invalid_shipments_rows"):
        await read_shipment_totals(
            settings,
            period,
            rule,
            transport=httpx.MockTransport(lambda request: handle(request, KEY)),
        )


async def test_assemblies_count_only_documents_linked_to_manufacturing(settings):
    settings.pilot_week_start = MONDAY
    unit = {"Ref_Key": KEY, "Code": "796", "Description": "шт"}
    product = {
        "Ref_Key": KEY,
        "LineNumber": "1",
        "Номенклатура_Key": OTHER,
        "Количество": "12",
        "ЕдиницаИзмерения": KEY,
        "ЕдиницаИзмерения_Type": "StandardODATA.Catalog_КлассификаторЕдиницИзмерения",
    }
    catalog = {
        "Ref_Key": OTHER,
        "Parent_Key": KEY,
        "ЕдиницаИзмерения_Key": KEY,
        "Description": "Свеча ароматическая",
    }

    def handle(request):
        assert request.method == "GET"
        route = request.url.path.rsplit("/", 1)[-1]
        projected = {
            ASSEMBLY_PRODUCTS: product,
            ITEM_RESOURCE: catalog,
            DEMAND_UNIT_RESOURCE: unit,
        }
        if route in projected:
            assert "Ref_Key eq guid" in request.url.params["$filter"]
            return httpx.Response(
                200, json={"odata.count": 1, "value": [projected[route]]}
            )
        assert route == ASSEMBLY_RESOURCE
        linked = (
            f"ЗаказНаПроизводство_Key ne guid'{EMPTY}'" in request.url.params["$filter"]
        )
        return httpx.Response(
            200,
            json={
                "odata.count": 1,
                "value": [
                    {
                        "Ref_Key": KEY,
                        "Posted": True,
                        "DeletionMark": False,
                        "Date": f"{MONDAY}T11:00:00",
                        "ВидОперации": "Сборка",
                        "ЗаказНаПроизводство_Key": OTHER if linked else EMPTY,
                    }
                ],
            },
        )

    period = WeekPeriod(start=MONDAY, end=MONDAY + timedelta(days=6))
    snapshot = await read_assembly_count(
        settings, period, transport=httpx.MockTransport(handle)
    )
    assert snapshot.count == 1
    profile = ProductionProfile(
        scope_key="f" * 64,
        folders={UUID(KEY): "candles", UUID(OTHER): "body", UUID(int=3): "diffusers"},
    )
    output = await read_assembly_count(
        settings, period, transport=httpx.MockTransport(handle), profile=profile
    )
    assert output.count == 0
    assert output.output == {"candles": 12, "diffusers": 0, "body": 0}
    overridden = await read_assembly_count(
        settings,
        period,
        transport=httpx.MockTransport(handle),
        profile=profile.model_copy(update={"items": {UUID(OTHER): "diffusers"}}),
    )
    assert overridden.output == {"candles": 0, "diffusers": 12, "body": 0}
    assert overridden.content_id != output.content_id
    unit["Code"] = "163"
    with pytest.raises(ODataIssue, match="unmapped_assembly_product_or_unit"):
        await read_assembly_count(
            settings, period, transport=httpx.MockTransport(handle), profile=profile
        )
    partial = await read_assembly_count(
        settings,
        period,
        transport=httpx.MockTransport(handle),
        profile=profile,
        allow_partial_output=True,
    )
    assert partial.count == 0 and partial.untallied_rows == 1


def test_december_production_keeps_previous_full_metrics_and_marks_partial_estimates(
    settings, tmp_path, monkeypatch
):
    runtime = create_runtime()
    file = WorkbookFile(body=b"synthetic", digest="timesheet-test")
    service = HybridWeekService(
        hybrid_archive(tmp_path / "owners.sqlite3", runtime.memory.owner_id),
        ODataWeekReports(runtime.memory.database, runtime.memory.owner_id),
        onec=settings,
        wb=WBSettings(_env_file=None, mode="mock"),
        marketplace=MarketplaceSettings(_env_file=None),
        workbooks=WeeklyWorkbookFiles(file, file, file),
    )
    request = OwnerReportRequest(week_start=date(2026, 12, 14), include_yoy=False)
    context = service._context(request, None)
    current, previous = context.periods.current, context.periods.previous
    area = DimensionRef(kind="area", id="candles", label="Свечи")
    hours = LaborHours(
        {"candles": Decimal(10), "diffusers": Decimal(0), "body": Decimal(0)},
        {},
        Decimal(0),
        0,
        (),
    )
    monkeypatch.setattr(
        "src.reports.owners.hybrid.read_labor_hours",
        lambda *_: {current.start: hours, previous.start: hours},
    )
    sources = tuple(
        service._source(
            context,
            "onec-assemblies",
            period,
            snapshot_id="output-test",
            version="output-test",
        )
        for period in (current, previous)
    )
    output = [
        WeeklyObservation("production", "recorded_output_units", 200, sources[0], area),
        WeeklyObservation("production", "output_units", 100, sources[1], area),
    ]
    labor_sources, labor = service._labor(context, output)
    report = build_hybrid_report(
        context,
        report_id="production-check",
        created_at=datetime.now().astimezone(),
        sources=(*sources, *labor_sources),
        observations=(*output, *labor),
    )
    section = next(
        item for item in report.sections if item.id == SectionId.PRODUCTION_PRODUCTS
    )
    candles = next(row for row in section.payload.areas if row.entity == area)
    metrics = {row.current.definition_id: row for row in candles.series}
    assert metrics["recorded_productivity"].current.value == 20
    assert metrics["recorded_labor_per_item"].current.value == Decimal("24.33")
    assert metrics["productivity"].previous.value == 10
    assert metrics["labor_per_item"].previous.value == Decimal("48.65")
    assert metrics["output_units"].previous_change is None
    _fonts()
    cells = _production_table([(area.label, candles.series)], "нед. 50")._cellvalues[1]
    values = [cell.getPlainText() for cell in cells]
    assert values[1:4] == ["200*", "100", "—"]
    assert values[6:] == ["20*", "10", "24,3*", "48,7"]


def test_company_total_counts_primary_sales_once_and_compares_a_common_scope(
    settings, tmp_path
):
    runtime = create_runtime()
    service = HybridWeekService(
        hybrid_archive(tmp_path / "owners.sqlite3", runtime.memory.owner_id),
        ODataWeekReports(runtime.memory.database, runtime.memory.owner_id),
        onec=settings,
        wb=WBSettings(_env_file=None, enabled=True, mode="live"),
        marketplace=MarketplaceSettings(
            _env_file=None, ozon_mode="live", yandex_mode="live"
        ),
    )
    context = service._context(OwnerReportRequest(week_start=MONDAY), None)
    buckets = {
        ChannelId.RETAIL: "retail-odata",
        ChannelId.ONLINE: "onec-online",
        ChannelId.WHOLESALE: "onec-wholesale",
        ChannelId.GOLDEN_APPLE: "onec-golden_apple",
        ChannelId.WB: "wb-finance",
        ChannelId.OZON: "ozon-realization",
        ChannelId.YANDEX: "yandex-finance",
    }
    sources = []
    observations = []

    def observe(channel, key, period, metric, value, *, primary=False):
        source = service._source(context, key, period, snapshot_id="fixture")
        sources.append(source)
        observations.append(
            WeeklyObservation(channel, metric, value, source, primary_revenue=primary)
        )

    for channel, key in buckets.items():
        observe(
            channel,
            key,
            context.periods.current,
            "revenue",
            0 if channel == ChannelId.YANDEX else 100,
            primary=True,
        )
    observe(
        ChannelId.OZON, "ozon-finance", context.periods.current, "accrual_net_rub", 900
    )
    observe(ChannelId.WB, "wb-orders", context.periods.current, "orders_units", 3500)
    for channel in (ChannelId.RETAIL, ChannelId.WB):
        observe(
            channel,
            buckets[channel],
            context.periods.previous,
            "revenue",
            80,
            primary=True,
        )
    report = build_hybrid_report(
        context,
        report_id="check",
        created_at=datetime.now().astimezone(),
        sources=tuple(sources),
        observations=tuple(observations),
    )
    summary = report.sections[0].payload
    revenue = next(
        s.current for s in summary.series if s.current.definition_id == "revenue"
    )
    assert revenue.value == 600
    assert len(revenue.source_refs) == 7
    assert not summary.missing_revenue_channels
    assert summary.previous_channels == (ChannelId.RETAIL, ChannelId.WB)
    [comparison] = summary.comparable_previous
    assert comparison.current.value == 200 and comparison.previous.value == 160
    assert comparison.previous_change.absolute == 40


async def test_hybrid_report_preserves_real_retail_and_mock_markets(
    settings, tmp_path, monkeypatch
):
    settings.pilot_week_start = MONDAY
    settings.shipments_profile_path = tmp_path / "shipment-profile.json"
    settings.shipments_profile_path.write_text(
        ShipmentProfile(
            scope_key=odata_report_scope_key(settings),
            rules=(
                ShipmentRule(
                    domain="online",
                    organization=UUID(KEY),
                    buyers=(UUID(OTHER),),
                    operation="ПродажаПокупателю",
                ),
                ShipmentRule(
                    domain="golden_apple",
                    organization=UUID(KEY),
                    buyers=(UUID(int=33),),
                    operation="ПродажаПокупателю",
                ),
                ShipmentRule(
                    domain="wholesale",
                    organization=UUID(KEY),
                    excluded_buyers=(UUID(OTHER), UUID(int=33)),
                    operation="ПродажаПокупателю",
                ),
            ),
        ).model_dump_json(),
        encoding="utf-8",
    )
    runtime = create_runtime()
    reports = ODataWeekReports(runtime.memory.database, runtime.memory.owner_id)

    async def read(config, day):
        return await read_odata_week_snapshot(
            config, day, transport=httpx.MockTransport(_endpoint)
        )

    async def assembly(*args, **kwargs):
        return AssemblySnapshot(
            count=2,
            content_id="synthetic-document-digest",
            output={"candles": 12, "diffusers": 3, "body": 0},
        )

    duplicate_invoice = False

    async def shipments(config, period, rule):
        id_ = (
            1
            if duplicate_invoice
            else ("online", "golden_apple", "wholesale").index(rule.domain) + 1
        )
        return ShipmentTotals(
            content_id="shipment-digest",
            documents=1,
            buyers=1,
            amount=42,
            average_document=21,
            amount_per_buyer=42,
            invoice_ids=frozenset({UUID(int=id_)}),
        )

    async def products(*args):
        return WeeklyProducts(
            content_id="product-digest",
            quantities={ChannelId.ONLINE: 4},
            top=(ProductRank(id=UUID(OTHER), label="Товар", revenue=42, units=4),),
        )

    monkeypatch.setattr("src.reports.onec_odata.read_odata_week_snapshot", read)
    monkeypatch.setattr("src.reports.owners.hybrid.read_assembly_count", assembly)
    monkeypatch.setattr("src.reports.owners.hybrid.read_shipment_totals", shipments)
    monkeypatch.setattr("src.reports.owners.hybrid.read_weekly_products", products)
    original = await reports.collect(settings, MONDAY)
    assert original.report is not None
    path = runtime.settings.resolve_path(runtime.settings.owner_reports_db_path)
    archive = hybrid_archive(path, runtime.memory.owner_id)
    service = HybridWeekService(
        archive,
        reports,
        onec=settings,
        wb=WBSettings(
            _env_file=None, enabled=True, mode="mock", db_path=tmp_path / "wb.sqlite3"
        ),
        marketplace=MarketplaceSettings(
            _env_file=None, ozon_mode="mock", yandex_mode="mock"
        ),
    )
    request = OwnerReportRequest(week_start=MONDAY)
    run = await service.create(request)
    assert run.status == "ready" and run.mode == "hybrid"
    snapshot = await archive.get(run.id)
    assert len(snapshot.sections) == 7
    references = {source.id: source for source in snapshot.sources}
    headline, _, retail, markets, commercial, production, _ = snapshot.sections
    revenue = retail.payload.series[0].current
    assert revenue.value == Decimal("19.91")
    assert references[revenue.source_refs[0]].snapshot_id == original.report.report_id
    headline_values = {
        row.current.definition_id: row.current for row in headline.payload.series
    }
    assert headline_values["revenue"].value is None
    assert headline_values["onec_shipment_revenue"].value == 126
    assert len(headline_values["onec_shipment_revenue"].source_refs) == 3
    assert headline_values["covered_revenue"].value == Decimal("145.91")
    assert set(headline.payload.missing_revenue_channels) == {
        ChannelId.WB,
        ChannelId.OZON,
        ChannelId.YANDEX,
    }
    assert production.payload.series[0].current.value == 2
    assert production.payload.series[1].current.value == 15
    assert production.payload.areas[0].series[0].current.value == 12
    assert production.payload.retail_online_top[0].series[0].current.value == 42
    online = next(
        row for row in commercial.payload.rows if row.channel == ChannelId.ONLINE
    )
    product_units = next(
        row.current for row in online.series if row.current.definition_id == "units"
    )
    assert product_units.value == 4
    assert references[product_units.source_refs[0]].binding_key == "onec-product-lines"
    market_rows = {row.channel: row for row in markets.payload.rows}
    ym = {
        row.current.definition_id: row.current for row in market_rows["yandex"].series
    }
    oz = {row.current.definition_id: row.current for row in market_rows["ozon"].series}
    assert ym["realization_after_all_discounts"].value == Decimal("695")
    assert oz["accrual_net_rub"].value == Decimal("350.10")
    assert oz["revenue"].value == Decimal("120") and ym["revenue"].value == Decimal(
        "755"
    )
    assert any(
        row.current.channel == "wb" and row.current.value is not None
        for row in markets.payload.expense_series
    )
    assert references[ym["orders_units"].source_refs[0]].mode == "mock"
    assert (await service.create(request)).id == run.id
    assert await hybrid_archive(path, "other-owner").get(run.id) is None
    [tool] = discussion_tools(runtime, run.id).definitions
    view = await tool.function(section=SectionId.MARKETPLACES, metric="accrual_net_rub")
    assert view.run.id == run.id and view.run.mode == "hybrid"
    assert any("Тестовые данные" in fact.text for fact in view.facts)

    service.marketplace = MarketplaceSettings(
        _env_file=None, ozon_mode="live", yandex_mode="live"
    )
    duplicate_invoice = True
    live_run = await service.create(request)
    assert live_run.status == "ready" and live_run.id != run.id
    partial = await archive.get(live_run.id)
    available = {
        row.current.definition_id: row.current.value
        for row in partial.sections[0].payload.series
    }
    assert available["covered_revenue"] == revenue.value
    assert available["revenue"] is None and available["onec_shipment_revenue"] is None
    assert partial.sections[2].payload.series[0].current.value == revenue.value
    live_keys = {"ozon-orders", "ozon-finance", "yandex-orders", "yandex-finance"}
    live_sources = [
        source for source in partial.sources if source.binding_key in live_keys
    ]
    assert {source.binding_key for source in live_sources} == live_keys
    assert all(
        source.mode == "live" and source.data_status == "unavailable"
        for source in live_sources
    )

    async def fail_if_called(*args, **kwargs):
        pytest.fail("Архив не должен повторно вызывать источники")

    monkeypatch.setattr(
        "src.reports.onec_odata.read_odata_week_snapshot", fail_if_called
    )
    monkeypatch.setattr(
        "src.reports.owners.hybrid.collect_ozon_analytics", fail_if_called
    )
    monkeypatch.setattr(
        "src.reports.owners.hybrid.collect_yandex_analytics", fail_if_called
    )
    monkeypatch.setattr(
        "src.reports.owners.hybrid.read_weekly_products", fail_if_called
    )
    app_path = Path(__file__).resolve().parents[2] / "src" / "main.py"
    app = AppTest.from_file(app_path, default_timeout=20)
    app.query_params["owner_report"] = run.id
    app.run()
    assert not app.exception
    assert len(app.tabs) == 7
    next(
        button for button in app.button if button.label == "Задать вопрос об отчёте"
    ).click().run()
    assert not app.exception
    assert app.session_state.messages[0]["report_context_id"] == run.id


async def test_scheduled_release_reuses_manual_calculation_and_returns_same_snapshot(
    settings, tmp_path, monkeypatch
):
    settings.pilot_week_start = MONDAY
    reads = []

    async def read(config, day):
        reads.append(day)
        return await read_odata_week_snapshot(
            config, day, transport=httpx.MockTransport(_endpoint)
        )

    monkeypatch.setattr("src.reports.onec_odata.read_odata_week_snapshot", read)
    reports = ODataWeekReports(SQLiteDatabase(tmp_path / "report.sqlite3"), "owner")
    manual = await reports.collect(settings, MONDAY)
    assert manual.report is not None
    assert (
        await run_weekly_report(reports, settings, _release_slot(10, 27))
    ).status == "waiting"
    first = await run_weekly_report(reports, settings, _release_slot(10, 28))
    repeated = await run_weekly_report(reports, settings, _release_slot(12, 0))
    assert first.status == repeated.status == "ready"
    assert first.report_id == repeated.report_id
    assert first.latest_ready_report_id == first.report_id
    assert first.attempts == repeated.attempts == 1
    assert first.updated_at == repeated.updated_at
    assert first.report_id is not None
    saved = await reports.get(str(first.report_id))
    assert saved is not None and saved.audit == manual.report.audit
    assert reads == [MONDAY, MONDAY]


async def test_scheduled_release_reserves_run_before_reading(
    settings, tmp_path, monkeypatch
):
    settings.pilot_week_start = MONDAY
    started = asyncio.Event()
    resume = asyncio.Event()

    async def read(config, day):
        started.set()
        await resume.wait()
        return await read_odata_week_snapshot(
            config, day, transport=httpx.MockTransport(_endpoint)
        )

    monkeypatch.setattr("src.reports.onec_odata.read_odata_week_snapshot", read)
    reports = ODataWeekReports(SQLiteDatabase(tmp_path / "report.sqlite3"), "owner")
    rejected = await run_weekly_report(
        reports,
        settings.model_copy(update={"pilot_week_start": None}),
        _release_slot(10, 28),
    )
    assert rejected.status == "blocked" and rejected.issue == "week_not_enabled"
    task = asyncio.create_task(
        run_weekly_report(reports, settings, _release_slot(10, 28))
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    try:
        repeated = await asyncio.wait_for(
            run_weekly_report(reports, settings, _release_slot(10, 28)), timeout=5
        )
        assert repeated.status == "running" and repeated.report_id is None
    finally:
        resume.set()
        first = await task
    assert first.status == "ready"
    assert len(await reports.recent()) == 1


async def test_scheduled_release_recovers_saved_snapshot_after_interruption(
    settings, tmp_path, monkeypatch
):
    settings.pilot_week_start = MONDAY

    async def read(config, day):
        return await read_odata_week_snapshot(
            config, day, transport=httpx.MockTransport(_endpoint)
        )

    monkeypatch.setattr("src.reports.onec_odata.read_odata_week_snapshot", read)
    reports = ODataWeekReports(SQLiteDatabase(tmp_path / "report.sqlite3"), "owner")
    manual_collect = reports.collect

    async def interrupted(*args, **kwargs):
        await manual_collect(*args, **kwargs)
        raise asyncio.CancelledError()

    monkeypatch.setattr(reports, "collect", interrupted)
    with pytest.raises(asyncio.CancelledError):
        await run_weekly_report(reports, settings, _release_slot(10, 28))

    async def forbidden(*args, **kwargs):
        pytest.fail("Повторное чтение рабочего источника")

    monkeypatch.setattr(reports, "collect", forbidden)
    recovered = await run_weekly_report(reports, settings, _release_slot(12, 0))
    assert recovered.status == "ready"
    snapshots = await reports.recent()
    assert len(snapshots) == 1
    assert snapshots[0].report_id == str(recovered.report_id)


async def test_scheduled_release_reports_incomplete_snapshot(
    settings, tmp_path, monkeypatch
):
    settings.pilot_week_start = MONDAY

    async def read(config, day):
        return await read_odata_week_snapshot(
            config,
            day,
            transport=httpx.MockTransport(
                lambda request: _endpoint(request, rub=False)
            ),
        )

    monkeypatch.setattr("src.reports.onec_odata.read_odata_week_snapshot", read)
    reports = ODataWeekReports(SQLiteDatabase(tmp_path / "report.sqlite3"), "owner")
    late = await run_weekly_report(reports, settings, _release_slot(12, 0))
    assert late.status == "late" and not await reports.recent()

    run = await run_weekly_report(reports, settings, _release_slot(10, 28))
    assert run.status == "partial" and run.issue == "report_incomplete"
    snapshots = await reports.recent()
    assert len(snapshots) == 1 and snapshots[0].audit.candidate is None


async def test_scheduled_release_limits_retries_after_transport_failure(
    settings, tmp_path, monkeypatch
):
    settings.pilot_week_start = MONDAY
    reads = []

    async def read(config, day):
        reads.append(day)
        raise ODataIssue("transport")

    monkeypatch.setattr("src.reports.onec_odata.read_odata_week_snapshot", read)
    reports = ODataWeekReports(SQLiteDatabase(tmp_path / "report.sqlite3"), "owner")
    failed = await run_weekly_report(reports, settings, _release_slot(10, 28))
    early = await run_weekly_report(reports, settings, _release_slot(10, 28, 30))
    assert failed.status == "failed" and failed.issue == "transport"
    assert failed.attempts == early.attempts == 1 and reads == [MONDAY]
    late = await run_weekly_report(reports, settings, _release_slot(12, 0))
    assert late.attempts == 1 and reads == [MONDAY]
    retried = await run_weekly_report(reports, settings, _release_slot(10, 30))
    exhausted = await run_weekly_report(reports, settings, _release_slot(10, 32))
    assert retried.attempts == exhausted.attempts == 2
    assert retried.status == exhausted.status == "failed"
    assert reads == [MONDAY, MONDAY] and not await reports.recent()


async def test_non_retryable_failure_preserves_latest_ready_in_scope(
    settings, tmp_path, monkeypatch
):
    settings.pilot_week_start = MONDAY

    async def initial_read(config, day):
        return await read_odata_week_snapshot(
            config, day, transport=httpx.MockTransport(_endpoint)
        )

    monkeypatch.setattr("src.reports.onec_odata.read_odata_week_snapshot", initial_read)
    reports = ODataWeekReports(SQLiteDatabase(tmp_path / "report.sqlite3"), "owner")
    manual = await reports.collect(settings, MONDAY)
    assert manual.report is not None
    reads = []

    async def unauthorized(config, day):
        reads.append(day)
        raise ODataIssue("http_error", 401)

    monkeypatch.setattr("src.reports.onec_odata.read_odata_week_snapshot", unauthorized)
    failed = await run_weekly_report(reports, settings, _release_slot(10, 28))
    repeated = await run_weekly_report(reports, settings, _release_slot(10, 34))
    assert failed.status == repeated.status == "failed"
    assert reads == [MONDAY]
    assert str(repeated.latest_ready_report_id) == manual.report.report_id
    other_scope = await run_weekly_report(
        reports,
        settings.model_copy(update={"username": SecretStr("other"), "enabled": False}),
        _release_slot(10, 34),
    )
    assert other_scope.latest_ready_report_id is None


async def test_interrupted_attempt_cannot_publish_after_it_is_reclaimed(
    settings, tmp_path, monkeypatch
):
    settings.pilot_week_start = MONDAY
    started = asyncio.Event()
    resume = asyncio.Event()
    attempts = []
    saved_results = []

    async def read(config, day):
        attempts.append(day)
        if len(attempts) == 1:
            started.set()
            await resume.wait()
        return await read_odata_week_snapshot(
            config, day, transport=httpx.MockTransport(_endpoint)
        )

    monkeypatch.setattr("src.reports.onec_odata.read_odata_week_snapshot", read)
    reports = ODataWeekReports(SQLiteDatabase(tmp_path / "report.sqlite3"), "owner")
    collect = reports.collect

    async def record_collect(*args, **kwargs):
        result = await collect(*args, **kwargs)
        saved_results.append(result.issue)
        return result

    monkeypatch.setattr(reports, "collect", record_collect)
    task = asyncio.create_task(
        run_weekly_report(reports, settings, _release_slot(10, 28))
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    try:
        early = await run_weekly_report(reports, settings, _release_slot(10, 32))
        assert early.status == "running" and early.attempts == 1
        recovered = await run_weekly_report(reports, settings, _release_slot(10, 33))
        assert recovered.status == "ready" and recovered.attempts == 2
    finally:
        resume.set()
        old = await asyncio.wait_for(task, timeout=5)
    assert old.status == "ready" and old.report_id == recovered.report_id
    assert saved_results == [None, "release_superseded"]
    assert len(await reports.recent()) == 1


async def test_release_migrates_existing_record_and_keeps_its_snapshot_id(
    settings, tmp_path, monkeypatch
):
    settings.pilot_week_start = MONDAY
    reports = ODataWeekReports(SQLiteDatabase(tmp_path / "report.sqlite3"), "owner")
    async with reports.database.connect() as connection:
        await connection.execute("""CREATE TABLE onec_odata_weekly_releases (
            owner_id TEXT NOT NULL, scope_key TEXT NOT NULL, week_start TEXT NOT NULL,
            report_id TEXT NOT NULL, status TEXT NOT NULL, updated_at TEXT NOT NULL,
            issue TEXT, PRIMARY KEY (owner_id, scope_key, week_start)
        )""")
        await connection.execute(
            "INSERT INTO onec_odata_weekly_releases VALUES (?, ?, ?, ?, 'failed', ?, 'transport')",
            (
                "owner",
                odata_report_scope_key(settings),
                MONDAY.isoformat(),
                KEY,
                _release_slot(10, 28).checked_at.isoformat(),
            ),
        )
        await connection.commit()

    async def read(config, day):
        return await read_odata_week_snapshot(
            config, day, transport=httpx.MockTransport(_endpoint)
        )

    monkeypatch.setattr("src.reports.onec_odata.read_odata_week_snapshot", read)
    observed = await read_weekly_release(reports, settings, _release_slot(10, 30))
    assert observed.status == "failed" and observed.attempts == 1
    async with reports.database.connect() as connection:
        async with connection.execute(
            "PRAGMA table_info(onec_odata_weekly_releases)"
        ) as cursor:
            assert "attempts" not in {row["name"] for row in await cursor.fetchall()}

    resumed = await run_weekly_report(reports, settings, _release_slot(10, 30))
    assert resumed.status == "ready" and resumed.attempts == 2
    assert str(resumed.latest_ready_report_id) == str(resumed.report_id) == KEY


async def test_release_and_archive_survive_online_sqlite_backup(
    settings, tmp_path, monkeypatch
):
    settings.pilot_week_start = MONDAY

    async def read(config, day):
        return await read_odata_week_snapshot(
            config, day, transport=httpx.MockTransport(_endpoint)
        )

    monkeypatch.setattr("src.reports.onec_odata.read_odata_week_snapshot", read)
    source_path = tmp_path / "source.sqlite3"
    restored_path = tmp_path / "restored.sqlite3"
    reports = ODataWeekReports(SQLiteDatabase(source_path), "owner")
    slot = _release_slot(10, 28)
    async with reports.database.connect():
        original = await run_weekly_report(reports, settings, slot)
        assert original.status == "ready" and original.report_id is not None
        assert Path(f"{source_path}-wal").stat().st_size > 0
        with (
            closing(sqlite3.connect(source_path)) as source,
            closing(sqlite3.connect(restored_path)) as destination,
        ):
            source.backup(destination)
            assert destination.execute("PRAGMA integrity_check").fetchall() == [("ok",)]

    async def forbidden(*args):
        pytest.fail("Запуск после восстановления не должен повторять чтение 1С")

    monkeypatch.setattr("src.reports.onec_odata.read_odata_week_snapshot", forbidden)
    restored = ODataWeekReports(SQLiteDatabase(restored_path), "owner")
    assert await read_weekly_release(restored, settings, slot) == original
    assert await run_weekly_report(restored, settings, slot) == original
    assert await restored.get(str(original.report_id)) == await reports.get(
        str(original.report_id)
    )
    assert await restored.get_store_evidence(str(original.report_id))
    other_owner = ODataWeekReports(restored.database, "other")
    assert await other_owner.get(str(original.report_id)) is None
    assert (
        await read_weekly_release(other_owner, settings, slot)
    ).latest_ready_report_id is None


def _endpoint(
    request,
    modify_lines=None,
    rub=True,
    item_kind="Запас",
    include_return=False,
    return_store=KEY,
):
    resource = request.url.path.rsplit("/", 1)[-1]
    query = request.url.params
    assert request.method == "GET" and not request.content
    if resource == ITEM_RESOURCE:
        rows = [{"Ref_Key": KEY, "ТипНоменклатуры": item_kind}] if item_kind else []
        return httpx.Response(200, json={"odata.count": str(len(rows)), "value": rows})
    if resource == STORE_RESOURCE:
        ids = re.findall(r"guid'([^']+)'", query["$filter"])
        rows = [
            {
                "Ref_Key": ref,
                "ТипСтруктурнойЕдиницы": "Розница",
                "Description": "Пилотная точка",
            }
            for ref in ids
        ]
        return httpx.Response(200, json={"odata.count": str(len(rows)), "value": rows})
    if resource.startswith("Catalog_Валюты("):
        assert query["$select"] == "Code"
        return httpx.Response(200, json={"Code": "643" if rub else "840"})
    assert query["$inlinecount"] == "allpages"
    if resource.endswith("_Запасы"):
        assert query["$filter"] == f"Ref_Key eq guid'{KEY}'"
        line = _line()
        if resource == f"{RECEIPTS[1]}_Запасы":
            assert include_return
            line |= {"Количество": "0.5", "Сумма": "5.01", "Всего": "5.01"}
        else:
            assert resource == f"{RECEIPTS[0]}_Запасы"
        data = {"odata.count": "1", "value": [line]}
        return httpx.Response(200, json=modify_lines(data) if modify_lines else data)
    assert resource in RECEIPTS
    date_filter = re.search(r"Date ge datetime'(\d{4}-\d{2}-\d{2})", query["$filter"])
    assert (
        date_filter and "Posted eq true and DeletionMark eq false" in query["$filter"]
    )
    rows = []
    if date_filter[1] == str(MONDAY):
        if resource == RECEIPTS[0]:
            rows = [_header()]
        elif include_return:
            rows = [
                _header()
                | {"СуммаДокумента": "5.01", "СтруктурнаяЕдиница_Key": return_store}
            ]
    return httpx.Response(200, json={"odata.count": str(len(rows)), "value": rows})


async def test_retail_month_reads_only_the_requested_days(settings):
    start, end = date(2026, 12, 1), date(2026, 12, 20)
    settings.report_from = start
    settings.report_through = end
    calls = []

    def handle(request):
        resource = request.url.path.rsplit("/", 1)[-1]
        if resource not in RECEIPTS:
            return _endpoint(request)
        assert request.method == "GET" and not request.content
        filters = request.url.params["$filter"]
        first, exclusive = re.findall(r"datetime'(\d{4}-\d{2}-\d{2})", filters)
        day = date.fromisoformat(first)
        assert date.fromisoformat(exclusive) == day + timedelta(days=1)
        calls.append((resource, day))
        rows = (
            [_header() | {"Date": f"{end}T11:00:00"}]
            if day == end and resource == RECEIPTS[0]
            else []
        )
        return httpx.Response(200, json={"odata.count": len(rows), "value": rows})

    result = await read_odata_report_snapshot(
        settings, start, end, transport=httpx.MockTransport(handle)
    )
    assert result.audit.week_end_exclusive == end + timedelta(days=1)
    assert result.audit.candidate.net_revenue == Decimal("19.91")
    assert set(calls) == {
        (resource, start + timedelta(days=i))
        for resource in RECEIPTS
        for i in range(20)
    }
    with pytest.raises(ODataIssue, match="report_period_not_enabled"):
        await read_odata_report_snapshot(
            settings,
            start,
            end + timedelta(days=1),
            transport=httpx.MockTransport(handle),
        )
    assert len(calls) == 40


async def test_week_audit_checks_line_reconciliation_and_omits_raw_data(settings):
    audit = await read_odata_week_audit(
        settings, MONDAY, transport=httpx.MockTransport(_endpoint)
    )
    assert audit.currency == "RUB" and audit.business_verified is False
    assert audit.week_end_exclusive == date(2026, 12, 7)
    assert audit.sales.documents == audit.sales.stock_lines == 1
    assert audit.sales.documents_without_store == 0
    assert audit.sales.lines_without_store == 1
    assert audit.sales.documents_with_different_stock_amount == 1
    assert audit.sales.documents_with_different_stock_total == 0
    assert (
        audit.sales.stock_total_sum
        == audit.sales.document_amount_sum
        == Decimal("19.91")
    )
    assert audit.returns.documents == 0
    assert audit.candidate.net_revenue == Decimal("19.91")
    assert audit.candidate.sale_documents_with_included_lines == 1
    assert KEY not in audit.model_dump_json()


async def test_unconfirmed_currency_omits_monetary_diagnostics(settings):
    audit = await read_odata_week_audit(
        settings,
        MONDAY,
        transport=httpx.MockTransport(lambda r: _endpoint(r, rub=False)),
    )
    assert audit.currency is None
    assert audit.sales.document_amount_sum is None
    assert audit.sales.stock_amount_sum is None
    assert audit.sales.documents_with_different_stock_total is None
    assert audit.candidate is None


async def test_service_amount_and_quantity_are_separate_from_stock_units(settings):
    transport = httpx.MockTransport(lambda r: _endpoint(r, item_kind="Услуга"))
    audit = await read_odata_week_audit(settings, MONDAY, transport=transport)
    assert audit.candidate.net_revenue == Decimal("19.91")
    assert audit.candidate.net_stock_quantity == 0
    assert audit.candidate.net_quantity_including_services == 1


async def test_returns_reduce_revenue_and_units_but_preserve_sale_count(settings):
    transport = httpx.MockTransport(lambda r: _endpoint(r, include_return=True))
    audit = await read_odata_week_audit(settings, MONDAY, transport=transport)
    assert audit.returns.documents == 1
    assert audit.candidate.net_revenue == Decimal("14.90")
    assert audit.candidate.net_stock_quantity == Decimal("0.5")
    assert audit.candidate.sale_documents_with_included_lines == 1


@pytest.mark.parametrize("difference", ["0", "0.01"])
async def test_sales_register_control_compares_signed_amount_and_quantity(
    settings, difference
):
    seen = []

    def endpoint(request):
        if not request.url.path.endswith(SALES_REGISTER):
            return _endpoint(request, include_return=True)
        seen.append(request)
        query = request.url.params
        assert query["$select"] == ",".join(SALES_REGISTER_FIELDS)
        recorder = next(e for e in RECEIPTS if query["$filter"].endswith(f".{e}'"))
        rows = []
        if f"datetime'{MONDAY}T00:00:00'" in query["$filter"].split(" and ")[0]:
            sale = recorder == RECEIPTS[0]
            rows = [
                {
                    "Recorder": KEY,
                    "Recorder_Type": f"StandardODATA.{recorder}",
                    "Period": f"{MONDAY}T11:00:00",
                    "Active": True,
                    "LineNumber": "1",
                    "Количество": "1" if sale else "-0.5",
                    "Сумма": str(Decimal("19.91") + Decimal(difference))
                    if sale
                    else "-5.01",
                }
            ]
        return httpx.Response(200, json={"odata.count": str(len(rows)), "value": rows})

    snapshot = await read_odata_week_snapshot(
        settings, MONDAY, transport=httpx.MockTransport(endpoint), check_register=True
    )
    check = snapshot.register_check
    assert check.status == ("matched" if difference == "0" else "mismatch")
    assert check.sales.register_documents == check.returns.register_documents == 1
    assert check.sales.amount_mismatches == int(difference != "0")
    assert check.returns.amount_mismatches == check.returns.quantity_mismatches == 0
    assert check.business_verified is False and KEY not in check.model_dump_json()
    assert len(seen) == 14
    with pytest.raises(ODataIssue, match="read_only"):
        await require_read_only(
            seen[0], base=httpx.URL(settings.endpoint()), weekly=True
        )


@pytest.mark.parametrize("item_kind", ["ПодарочныйСертификат", "", "НеизвестныйТип"])
async def test_certificate_exclusion_requires_resolved_item_type(settings, item_kind):
    transport = httpx.MockTransport(lambda r: _endpoint(r, item_kind=item_kind))
    audit = await read_odata_week_audit(settings, MONDAY, transport=transport)
    if item_kind == "ПодарочныйСертификат":
        assert (
            audit.candidate.net_revenue
            == audit.candidate.sale_documents_with_included_lines
            == 0
        )
    else:
        assert audit.candidate is None
        assert audit.candidate_issues == ("item_type_not_confirmed",)


@pytest.mark.parametrize(
    ("patch", "code"),
    [
        ({"odata.count": "2"}, "incomplete_collection"),
        ({"odata.nextLink": "https://other.invalid/private"}, "incomplete_collection"),
        ({"value": [_line() | {"Ref_Key": OTHER}]}, "invalid_rows"),
        ({"odata.count": "2", "value": [_line(), _line()]}, "invalid_rows"),
    ],
)
async def test_rejects_incomplete_or_unbound_lines(settings, patch, code):
    with pytest.raises(ODataIssue, match=code):
        await read_odata_week_audit(
            settings,
            MONDAY,
            transport=httpx.MockTransport(lambda r: _endpoint(r, lambda d: d | patch)),
        )


async def test_invalid_week_is_rejected_before_network(settings):
    def endpoint(request):
        pytest.fail("Неделя должна быть отклонена до обращения к 1С")

    for day in (date(2026, 12, 1), date(9999, 12, 27)):
        with pytest.raises(ODataIssue, match="week_not_enabled"):
            await read_odata_week_audit(
                settings, day, transport=httpx.MockTransport(endpoint)
            )


async def test_mcp_week_tool_saves_and_reopens_only_owned_snapshot(
    settings, monkeypatch
):
    settings.pilot_week_start = MONDAY
    reads = []

    async def audit(config, day):
        reads.append(day)
        return await read_odata_week_snapshot(
            config, day, transport=httpx.MockTransport(_endpoint)
        )

    monkeypatch.setattr("src.reports.onec_odata.read_odata_week_snapshot", audit)
    runtime = create_runtime(odata=settings)
    assert ODATA_WEEK_TOOL not in create_runtime().tools.names
    assert (
        ODATA_WEEK_TOOL
        not in create_runtime(
            odata=settings.model_copy(update={"pilot_week_start": None})
        ).tools.names
    )
    model_tools = {entry.name: entry for entry in runtime.tools.agent_tools()}
    async with Client(create_server(runtime)) as client:
        tools = {entry.name: entry for entry in await client.list_tools()}
        assert not tools[ODATA_WEEK_TOOL].annotations.read_only_hint
        assert not tools[ODATA_WEEK_TOOL].annotations.destructive_hint
        assert not tools[ODATA_WEEK_TOOL].annotations.idempotent_hint
        assert tools[ODATA_WEEK_TOOL].annotations.open_world_hint
        assert tools[ODATA_WEEK_TOOL].input_schema == (
            model_tools[ODATA_WEEK_TOOL].function_schema.json_schema
        )
        refused = await client.call_tool(ODATA_WEEK_TOOL, {"week_start": "2026-11-23"})
        assert refused.structured_content["issue"] == "week_not_enabled"
        assert not reads
        result = await client.call_tool(ODATA_WEEK_TOOL, {"week_start": str(MONDAY)})
    pilot = ODataWeekResult.model_validate(result.structured_content)
    database = runtime.memory.database
    reports = ODataWeekReports(database, runtime.memory.owner_id)
    assert pilot.report and await reports.get(pilot.report.report_id) == pilot.report
    assert pilot.report.drivers.average_check == Decimal("19.91")
    assert pilot.report.drivers.items_per_check == Decimal("1.00")
    zero = retail_drivers(
        pilot.report.audit.candidate.model_copy(
            update={"sale_documents_with_included_lines": 0}
        )
    )
    assert zero.average_check is zero.items_per_check is None
    assert await reports.recent() == (pilot.report,)
    evidence = await reports.get_store_evidence(pilot.report.report_id)
    assert str(evidence[0].store_id) == KEY
    assert KEY not in pilot.model_dump_json()
    assert evidence[0].label == "Пилотная точка" and evidence[0].drivers
    assert "Пилотная точка" not in pilot.model_dump_json()
    assert await ODataWeekReports(database, "other-owner").recent() == ()
    assert (
        await ODataWeekReports(database, "other-owner").get(pilot.report.report_id)
        is None
    )
    assert (
        await ODataWeekReports(database, "other-owner").get_store_evidence(
            pilot.report.report_id
        )
        is None
    )
    assert reads == [MONDAY]
    messages = [
        ModelRequest(parts=[ToolReturnPart(ODATA_WEEK_TOOL, result.structured_content)])
    ]
    assert odata_report_id(messages) == pilot.report.report_id
    answer = build_onec_answer(messages)
    assert answer.fact_count == 5 and "19.91 ₽" in answer.text
    assert "Бизнес-приёмка ожидается" in answer.text and "20.01" not in answer.text
    with pytest.raises(ValueError, match="локальной моделью"):
        _ = [
            part
            async for part in stream_reply(
                "Продолжи",
                messages,
                ChatSettings(_env_file=None, base_url="https://llm.example.test/v1"),
            )
        ]


async def test_saved_odata_week_opens_from_chat_and_from_reports(settings, monkeypatch):
    settings.pilot_week_start = MONDAY

    async def audit(config, day):
        return await read_odata_week_snapshot(
            config, day, transport=httpx.MockTransport(_endpoint)
        )

    monkeypatch.setattr("src.reports.onec_odata.read_odata_week_snapshot", audit)
    runtime = create_runtime()
    reports = ODataWeekReports(runtime.memory.database, runtime.memory.owner_id)
    result = await reports.collect(settings, MONDAY)
    assert result.report

    async def forbidden(*args, **kwargs):
        pytest.fail("Открытие снимка должно читать только локальную SQLite")

    monkeypatch.setattr("src.reports.onec_odata.read_odata_week_snapshot", forbidden)
    app_path = Path(__file__).resolve().parents[2] / "src/main.py"
    app = AppTest.from_file(app_path, default_timeout=20)
    app.session_state.messages = [
        {
            "role": "assistant",
            "content": "Пилотный отчёт",
            "onec_odata_report_id": result.report.report_id,
        }
    ]
    app.run()
    next(b for b in app.button if b.label == "Открыть недельный пилот 1С").click().run()
    assert not app.exception
    assert "19.91 ₽" in "\n".join(m.value for m in app.markdown)
    reopened = AppTest.from_file(app_path, default_timeout=20).run()
    reopened.sidebar.radio[0].set_value("Отчёты 1С").run()
    reopened.radio(key="onec_report_source").set_value(
        "Рабочая УНФ · пилот OData"
    ).run()
    assert not reopened.exception
    assert "19.91 ₽" in "\n".join(m.value for m in reopened.markdown)
    next(b for b in reopened.button if b.label == "Открыть в отчёте ЛПР").click().run()
    assert not reopened.exception
    assert len(reopened.metric) == 4
    assert any("Частичный отчёт ЛПР" in item.value for item in reopened.warning)
    assert reopened.dataframe[0].value.iloc[0]["Торговая точка"] == "Пилотная точка"
    restored = AppTest.from_file(app_path, default_timeout=20)
    restored.query_params["owner_report"] = result.report.report_id
    restored.run()
    assert not restored.exception
    assert [item.value for item in restored.metric] == [
        item.value for item in reopened.metric
    ]
    next(
        b for b in restored.button if b.label == "Задать вопрос об отчёте"
    ).click().run()
    assert restored.title[0].value == "Обсуждение отчёта"
    assert (
        restored.session_state.messages[0]["report_context_id"]
        == result.report.report_id
    )

    [tool] = discussion_tools(runtime, result.report.report_id).definitions
    view = await tool.function(metric="revenue")
    assert view.run.id == result.report.report_id and view.run.mode == "live"
    [fact] = view.facts
    assert fact.text == "Нетто-выручка — 19,91 ₽"
    assert not (await tool.function(metric="прибыль")).facts
    assert not (await tool.function(dimension="Пилотная точка")).facts
    with pytest.raises(ValueError, match="локальной моделью"):
        _ = [
            part
            async for part in stream_reply(
                "Какая была выручка?",
                [],
                ChatSettings(_env_file=None, base_url="https://llm.example.test/v1"),
                report_id=result.report.report_id,
            )
        ]


async def test_release_status_opens_ready_archive_after_failure(settings, monkeypatch):
    settings.pilot_week_start = MONDAY

    async def read(config, day):
        return await read_odata_week_snapshot(
            config, day, transport=httpx.MockTransport(_endpoint)
        )

    runtime = create_runtime()
    reports = ODataWeekReports(runtime.memory.database, runtime.memory.owner_id)
    monkeypatch.setattr("src.reports.onec_odata.read_odata_week_snapshot", read)
    archived = await reports.collect(settings, MONDAY)
    assert archived.report is not None

    async def read_partial(config, day):
        return await read_odata_week_snapshot(
            config,
            day,
            transport=httpx.MockTransport(
                lambda request: _endpoint(request, rub=False)
            ),
        )

    monkeypatch.setattr("src.reports.onec_odata.read_odata_week_snapshot", read_partial)
    partial = await reports.collect(settings, MONDAY)
    assert partial.report is not None and partial.report.audit.candidate is None

    async def fail_read(*args):
        raise ODataIssue("transport")

    monkeypatch.setattr("src.reports.onec_odata.read_odata_week_snapshot", fail_read)
    failed = await run_weekly_report(reports, settings, _release_slot(10, 28))
    assert failed.status == "failed"

    async def forbidden(*args):
        pytest.fail("Просмотр статуса должен читать только локальный архив")

    monkeypatch.setattr("src.reports.onec_odata.read_odata_week_snapshot", forbidden)
    monkeypatch.setattr("src.ui.onec_reports.ODataSettings", lambda: settings)
    monkeypatch.setattr(
        "src.ui.onec_reports.plan_weekly_report", lambda *args: _release_slot(10, 30)
    )
    app_path = Path(__file__).resolve().parents[2] / "src/main.py"
    app = AppTest.from_file(app_path, default_timeout=20).run()
    app.sidebar.radio[0].set_value("Отчёты 1С").run()
    app.radio(key="onec_report_source").set_value("Рабочая УНФ · пилот OData").run()
    assert not app.exception
    assert any(item.value == "Плановый выпуск" for item in app.subheader)
    assert any("Связь с 1С прервалась." in item.value for item in app.warning)
    assert any("попыток 1" in item.value for item in app.caption)
    app.selectbox(key="onec_odata_report_selection").set_value(
        partial.report.report_id
    ).run()
    next(
        button
        for button in app.button
        if button.label == "Открыть последнюю готовую сводку"
    ).click().run()
    assert not app.exception
    assert (
        app.selectbox(key="onec_odata_report_selection").value
        == archived.report.report_id
    )
    assert "19.91 ₽" in "\n".join(item.value for item in app.markdown)
    assert (
        await read_weekly_release(reports, settings, _release_slot(10, 30))
    ).attempts == 1


async def test_week_comparison_uses_saved_prior_version_and_source_scope(
    settings, monkeypatch
):
    previous_week = MONDAY - timedelta(days=7)
    sample = await read_odata_week_snapshot(
        settings, MONDAY, transport=httpx.MockTransport(_endpoint)
    )
    prior_amount = Decimal("10")
    days_read = []

    async def audit(config, day):
        days_read.append(day)
        candidate = sample.audit.candidate
        if day == previous_week:
            candidate = candidate.model_copy(update={"net_revenue": prior_amount})
        return sample.model_copy(
            update={
                "audit": sample.audit.model_copy(
                    update={
                        "week_start": day,
                        "week_end_exclusive": day + timedelta(days=7),
                        "candidate": candidate,
                    }
                )
            }
        )

    monkeypatch.setattr("src.reports.onec_odata.read_odata_week_snapshot", audit)
    runtime = create_runtime()
    reports = ODataWeekReports(runtime.memory.database, runtime.memory.owner_id)
    prev_settings = settings.model_copy(update={"pilot_week_start": previous_week})
    current_settings = settings.model_copy(update={"pilot_week_start": MONDAY})
    first = (await reports.collect(prev_settings, previous_week)).report
    current = (await reports.collect(current_settings, MONDAY)).report
    assert first.previous is None
    assert current.previous.report_id == first.report_id
    assert current.previous.net_revenue.absolute == Decimal("9.91")
    assert current.previous.net_revenue.percent == Decimal("99.10")
    assert current.previous.sale_checks.absolute == 0
    prior_amount = Decimal("0")
    zero = (await reports.collect(prev_settings, previous_week)).report
    change = compare_retail_weeks(current, zero)
    assert change.net_revenue.absolute == Decimal("19.91")
    assert change.net_revenue.percent is None
    assert (await reports.get(current.report_id)).previous.report_id == first.report_id
    other_scope = current_settings.model_copy(
        update={"web_url": SecretStr("https://onec.example.test/other/")}
    )
    assert (await reports.collect(other_scope, MONDAY)).report.previous is None
    other = ODataWeekReports(runtime.memory.database, "other")
    assert (await other.collect(current_settings, MONDAY)).report.previous is None
    assert days_read == [previous_week, MONDAY, previous_week, MONDAY, MONDAY]


async def test_offline_store_control_detects_offsetting_errors(
    settings, monkeypatch, tmp_path, capsys
):
    settings.pilot_week_start = MONDAY

    async def read(config, day):
        return await read_odata_week_snapshot(
            config,
            day,
            transport=httpx.MockTransport(
                lambda req: _endpoint(req, include_return=True, return_store=OTHER)
            ),
        )

    monkeypatch.setattr("src.reports.onec_odata.read_odata_week_snapshot", read)
    runtime = create_runtime()
    reports = ODataWeekReports(runtime.memory.database, runtime.memory.owner_id)
    saved = await reports.collect(settings, MONDAY)
    report = saved.report
    assert report and report.audit.candidate.net_revenue == Decimal("14.90")
    evidence = await reports.get_store_evidence(report.report_id)
    assert [row.candidate.net_revenue for row in evidence] == [
        Decimal("19.91"),
        Decimal("-5.01"),
    ]

    async def forbidden(*args, **kwargs):
        pytest.fail("Сверка должна использовать только сохранённый снимок")

    monkeypatch.setattr("src.reports.onec_odata.read_odata_week_snapshot", forbidden)
    assert await reconcile_cli(report.report_id, None) == 0
    template = json.loads(capsys.readouterr().out)
    assert [row["store_id"] for row in template["stores"]] == [KEY, OTHER]
    assert all(row["net_revenue"] is None for row in template["stores"])
    input_rows = [
        {
            "store_id": KEY,
            "net_revenue": "19.91",
            "returns": "0.00",
            "sale_checks": 1,
            "quantity": "1",
        },
        {
            "store_id": OTHER,
            "net_revenue": "-5.01",
            "returns": "5.01",
            "sale_checks": 0,
            "quantity": "-0.5",
        },
    ]
    payload = {
        "schema_version": 1,
        "source_name": "Синтетический контроль",
        "week_start": str(MONDAY),
        "currency": "RUB",
        "quantity_basis": "stock_and_services",
        "stores": input_rows,
    }
    file = tmp_path / "control.json"
    file.write_text(json.dumps(payload), encoding="utf-8")
    assert await reconcile_cli(report.report_id, file) == 0
    matched = json.loads(capsys.readouterr().out)
    assert matched["business_verified"] is False
    assert all(row["status"] == "matched" for row in matched["stores"])

    input_rows[0]["net_revenue"] = "19.90"
    input_rows[1]["net_revenue"] = "-5.00"
    file.write_text(json.dumps(payload), encoding="utf-8")
    assert await reconcile_cli(report.report_id, file) == 1
    diff = json.loads(capsys.readouterr().out)
    assert [row["metrics"]["net_revenue"]["difference"] for row in diff["stores"]] == [
        "0.01",
        "-0.01",
    ]
    control = ODataStoreControl.model_validate(payload)
    assert (
        reconcile_odata_stores(report, None, control).issue == "store_evidence_missing"
    )
    assert (
        reconcile_odata_stores(
            report,
            evidence,
            control.model_copy(update={"week_start": date(2026, 11, 23)}),
        ).status
        == "not_comparable"
    )
    missing = reconcile_odata_stores(
        report, evidence, control.model_copy(update={"stores": control.stores[:1]})
    )
    assert missing.stores[-1].status == "missing_in_control"
    uncovered = reconcile_odata_stores(report, evidence[:1], control)
    assert uncovered.stores[-1].status == "missing_in_snapshot"
    input_rows[1]["store_id"] = KEY
    with pytest.raises(ValidationError, match="уникальные"):
        ODataStoreControl.model_validate(payload)
    input_rows.pop()
    input_rows[0]["net_revenue"] = "19.901"
    with pytest.raises(ValidationError, match="decimal places"):
        ODataStoreControl.model_validate(payload)


@pytest.mark.parametrize(
    "status,unpaid", [("Пробит", False), ("Отложен", False), ("Пробит", True)]
)
async def test_archive_sales_are_checked_even_if_server_ignores_filter(
    settings, status, unpaid
):
    from src.integrations.onec.odata import open_odata_client
    from src.integrations.onec.odata_week import _read_kind

    day = date(2025, 12, 1)

    def handle(request):
        assert request.method == "GET" and not request.content
        if request.url.path.endswith("_Запасы"):
            rows = [_line()]
        else:
            scope = request.url.params["$filter"]
            assert "Posted eq false and DeletionMark eq true" in scope
            assert "Статус eq 'Пробит'" in scope
            assert "ЧекНеОплаченПослеПробития eq false" in scope
            rows = [
                _header()
                | {
                    "Date": f"{day}T11:00:00",
                    "Posted": False,
                    "DeletionMark": True,
                    "Статус": status,
                    "ЧекНеОплаченПослеПробития": unpaid,
                }
            ]
        return httpx.Response(200, json={"value": rows, "odata.count": len(rows)})

    base = settings.endpoint()
    async with open_odata_client(
        settings, base, httpx.MockTransport(handle), weekly=True
    ) as client:
        read = _read_kind(client, base, RECEIPTS[0], day, days=1, archive_2025=True)
        if unpaid or status != "Пробит":
            with pytest.raises(ODataIssue, match="invalid_archive_sale"):
                await read
        else:
            headers, lines = await read
            assert len(headers) == len(lines) == 1


def test_archive_is_opt_in_and_does_not_cross_year_boundary(settings):
    from src.integrations.onec.odata import report_intervals

    start, end = date(2025, 12, 30), date(2026, 1, 3)
    settings.report_from = start
    assert not settings.uses_archive(start, end)
    settings.archive_2025 = True
    assert settings.uses_archive(start, end)
    assert not settings.uses_archive(start - timedelta(days=1), end)
    assert not settings.uses_archive(end, end)
    assert list(report_intervals(start, end, 7, True)) == [
        (start, date(2025, 12, 31), True),
        (date(2026, 1, 1), end, False),
    ]


async def test_only_empty_unassigned_archived_invoices_are_skipped(settings):
    day = date(2025, 12, 1)
    settings.report_from = day
    settings.archive_2025 = True
    period = WeekPeriod(start=day, end=day + timedelta(days=6))
    rule = ShipmentRule(
        domain="wholesale",
        organization=KEY,
        excluded_buyers=(OTHER,),
        operation="ПродажаПокупателю",
    )

    def handle(request):
        assert request.method == "GET"
        if "Catalog_Валюты" in request.url.path:
            return httpx.Response(200, json={"Code": "643"})
        scope = request.url.params["$filter"]
        assert "Posted eq false and DeletionMark eq true" in scope
        rows = []
        if f"Date ge datetime'{day}" in scope:
            sale = _header()
            del sale["СтруктурнаяЕдиница_Key"]
            sale.update(
                {
                    "Date": f"{day}T12:00:00",
                    "Posted": False,
                    "DeletionMark": True,
                    "ВидОперации": rule.operation,
                    "Организация_Key": KEY,
                    "Контрагент_Key": KEY,
                }
            )
            rows = [
                sale,
                sale
                | {"Ref_Key": OTHER, "Контрагент_Key": EMPTY, "СуммаДокумента": amount},
            ]
        return httpx.Response(200, json={"value": rows, "odata.count": len(rows)})

    amount = "0"
    snapshot = await read_shipment_totals(
        settings, period, rule, transport=httpx.MockTransport(handle)
    )
    assert snapshot.documents == snapshot.buyers == 1
    assert snapshot.amount == Decimal("19.91")
    amount = "1"
    with pytest.raises(ODataIssue, match="invalid_shipments_rows"):
        await read_shipment_totals(
            settings, period, rule, transport=httpx.MockTransport(handle)
        )


def test_year_comparison_includes_only_shared_permanent_stores(settings, tmp_path):
    from src.reports.owners.models import MonthlyOwnerReportRequest

    runtime = create_runtime()
    service = HybridWeekService(
        hybrid_archive(tmp_path / "year.sqlite3", runtime.memory.owner_id),
        ODataWeekReports(runtime.memory.database, runtime.memory.owner_id),
        onec=settings,
        wb=WBSettings(_env_file=None, enabled=True, mode="live"),
        marketplace=MarketplaceSettings(
            _env_file=None, ozon_mode="live", yandex_mode="live"
        ),
    )
    context = service._context(
        MonthlyOwnerReportRequest(
            kind="year", month_start=date(2026, 1, 1), through=date(2026, 11, 30)
        ),
        None,
    )
    current, old = context.periods.distinct_periods
    sources = []
    observations = []
    for period, values in ((current, (110, 20, 50)), (old, (100, 10, 0))):
        source = service._source(context, "retail-odata", period, snapshot_id="fixture")
        sources.append(source)
        observations.append(
            WeeklyObservation(
                ChannelId.RETAIL, "revenue", sum(values), source, primary_revenue=True
            )
        )
        for name, amount in zip(
            ("Постоянный", "Выездная торговля", "Новый"), values, strict=True
        ):
            if amount:
                observations.append(
                    WeeklyObservation(
                        ChannelId.RETAIL,
                        "revenue",
                        amount,
                        source,
                        dimension=DimensionRef(
                            kind="store", id=name.replace(" ", "-"), label=name
                        ),
                    )
                )
    from src.reports.owners.weasy_pdf import render_print_html

    source = service._source(context, "onec-online", current, snapshot_id="online")
    sources.append(source)
    observations.append(
        WeeklyObservation(
            ChannelId.ONLINE, "revenue", 900, source, primary_revenue=True
        )
    )
    report = build_hybrid_report(
        context,
        report_id="year",
        created_at=datetime.now().astimezone(),
        sources=tuple(sources),
        observations=tuple(observations),
    )
    retail = report.sections[2].payload
    assert retail.comparable_store_ids == ("Постоянный",)
    assert retail.comparable_year_ago[0].year_ago_change.percent == 10
    assert retail.comparable_previous[0].previous_change.percent == 10
    summary = report.sections[0].payload
    assert summary.year_ago_channels == (ChannelId.RETAIL,)
    comparison = summary.comparable_year_ago[0]
    assert comparison.year_ago.value == 110
    assert comparison.year_ago_change.absolute == 70
    html = render_print_html(report)
    assert "Δ г/г" in html and "Выручка 2025" in html
    assert "сопоставимым каналам (1 из 2)" in html
    assert "К 2025 (1 из 2)" in html


@pytest.mark.parametrize(
    "label,folder,expected",
    [
        ("П/Ф Диффузор", "diffusers", "excluded"),
        ("ПФ спрей", "body", "excluded"),
        ("Набор свечей", "candles", "excluded"),
        ("Палочки для диффузора", "diffusers", "excluded"),
        ("АРХИВ Светлая 120, свеча - Океан", None, "candles"),
        ("КРЕМ", "candles", "body"),
        ("ДИФФУЗОР", "candles", "diffusers"),
        ("Тестер диффузор (мини)", None, "diffusers"),
        ("Стакан - аромат свеча", None, None),
    ],
)
def test_mixed_assembly_folders(label, folder, expected):
    from src.integrations.onec.odata_production import production_area

    assert production_area(label, folder) == expected


@pytest.mark.parametrize("duplicate", [True, False])
async def test_timesheet_area_requires_unique_match(settings, duplicate):
    from src.integrations.onec.odata import STAFF_RESOURCE, TIME_RESOURCE
    from src.integrations.onec.odata_timesheet import read_workshop_hints

    settings.report_from = MONDAY

    def handle(request):
        assert request.method == "GET" and not request.content
        route = request.url.path.split("/")[-1]
        keys = [OTHER, KEY] if duplicate else [OTHER]
        if route == STORE_RESOURCE:
            rows = [{"Ref_Key": KEY, "Description": "Производство свечей"}]
        elif route == TIME_RESOURCE:
            rows = [
                {
                    "Period": f"{MONDAY}T00:00:00",
                    "Active": True,
                    "Сотрудник_Key": id_,
                    "СтруктурнаяЕдиница_Key": KEY,
                    "Часов": 8,
                }
                for id_ in keys
            ]
        else:
            assert route == STAFF_RESOURCE
            rows = [
                {"Ref_Key": id_, "Description": "Тестовый Сотрудник Отчество"}
                for id_ in keys
            ]
        return httpx.Response(200, json={"value": rows, "odata.count": len(rows)})

    hints = await read_workshop_hints(
        settings, MONDAY, MONDAY, transport=httpx.MockTransport(handle)
    )
    assert hints.assignments == (
        {} if duplicate else {("тестовый", "сотрудник"): "candles"}
    )
    assert "тестовый" not in repr(hints)
    with pytest.raises(ODataIssue, match="week_not_enabled"):
        await read_workshop_hints(
            settings,
            MONDAY,
            MONDAY + timedelta(days=1),
            transport=httpx.MockTransport(handle),
        )
