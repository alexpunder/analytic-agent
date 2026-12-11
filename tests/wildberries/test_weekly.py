"""Недельные KPI, сравнения и повторное чтение снимков без сети и реальной LLM."""

import json
from copy import deepcopy
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from src.analytics.contracts import AnalysisPeriod
from src.analytics.wb_weekly import (
    SourceReference,
    WeekAccumulator,
    compare_metric,
    compare_weeks,
    iso_week_period,
    metric_value,
    year_ago_start,
)
from src.integrations.wildberries import summary as summary_module
from src.integrations.wildberries.models import WBDataset, WBRequest
from src.integrations.wildberries.service import WBService
from src.integrations.wildberries.summary import WBWeeklySummaryService

pytestmark = pytest.mark.anyio
TODAY = date(2026, 12, 10)
START = date(2026, 11, 30)


@pytest.fixture
def summary_service(wb_service):
    return WBWeeklySummaryService(wb_service)


@pytest.fixture
async def loaded_runs(wb_service):
    result = {}
    for kind in ("orders", "sales", "finance"):
        source = await wb_service.load(
            WBRequest(kind=kind, start="2026-11-23", end="2026-12-06")
        )
        result[kind] = source.run_id
    return result


@pytest.fixture
def save_run(wb_service, demo):
    async def save(
        source_kind,
        *,
        rows=None,
        status="complete",
        start="2026-11-23",
        end="2026-12-06",
        period="weekly",
        **updates,
    ):
        rows = deepcopy(demo["datasets"][source_kind] if rows is None else rows)
        run_id = str(uuid4())
        query = WBRequest(kind=source_kind, start=start, end=end, period=period)
        await wb_service.store.start(
            run_id,
            "mock",
            query.model_dump(mode="json") | {"mock_coverage": demo["period"]},
        )
        if rows:
            await wb_service.store.page(run_id, 1, json.dumps(rows, ensure_ascii=False))
        result = WBDataset(
            run_id=run_id,
            dataset_id=run_id,
            kind=source_kind,
            mode="mock",
            account_id="test-account",
            period=query,
            status=status,
            rows=len(rows),
            pages=int(bool(rows)),
        )
        result = result.model_copy(update=updates)
        await wb_service.store.finish(run_id, status, result.model_dump_json())
        return run_id

    return save


async def test_two_week_summary_matches_fixed_reference(
    summary_service, loaded_runs, monkeypatch
):
    async def no_reload(*args, **kwargs):
        pytest.fail("Чтение снимка не должно вызывать загрузчик")

    monkeypatch.setattr(summary_service.source, "load", no_reload)
    result = await summary_service.from_saved(
        START, loaded_runs, previous_runs=loaded_runs, as_of=TODAY
    )
    assert result.current.status == result.previous.status == "complete"
    current = result.current
    assert current.operational["orders_units"].value == 3
    assert current.operational["cancelled_order_units"].value == 0
    assert current.operational["operational_sales_units"].value == 2
    assert current.operational["operational_return_units"].value == 1
    financial = current.finance["RUB"]
    assert financial["financial_sale_units"].value == 2
    assert financial["financial_return_units"].value == 1
    assert financial["net_realized_units"].value == 1
    assert financial["revenue_before_spp"].value == Decimal("1500.00")
    assert financial["average_realized_price"].value == Decimal("1500.00")
    assert financial["realization_to_orders_ratio"].value == Decimal("33.33")
    assert result.previous.finance["RUB"]["revenue_before_spp"].value == Decimal(
        "3500.00"
    )
    change = result.wow.changes["finance/RUB/revenue_before_spp"]
    assert change.absolute == Decimal("-2000.00")
    assert change.percent == Decimal("-57.14")
    logistics = next(
        v
        for key, v in result.wow.changes.items()
        if key.startswith("expenses/")
        and "Логистика" in key
        and key.endswith("/logistics")
    )
    assert logistics.absolute == Decimal("30.00")
    assert logistics.percent == Decimal("50.00")
    assert result.yoy.status == "unavailable"
    assert current.unavailable_metrics["operating_profit"].value is None
    assert {r.run_id for r in current.sources} == set(loaded_runs.values())
    assert all(r.retrieved_at.utcoffset() is not None for r in current.sources)
    assert result.methodology_version == "wb-metrics-v1"
    payload = result.model_dump_json()
    assert '"revenue_before_spp"' in payload
    assert "exact_value" not in payload


async def test_expenses_without_sku_and_signed_adjustments_are_preserved(
    summary_service, save_run, demo
):
    rows = deepcopy(demo["datasets"]["finance"])
    for row in rows:
        if row["sellerOperName"] == "Хранение":
            row["nmId"] = 0
            row["paidStorage"] = "-50.125"
    run = await save_run("finance", rows=rows)
    result = await summary_service.from_saved(START, {"finance": run}, as_of=TODAY)
    groups = result.current.expense_groups["RUB"]
    storage = next(v for key, v in groups.items() if "Хранение" in key)
    assert storage["storage"].value == Decimal("-50.13")
    assert result.current.finance["RUB"]["revenue_before_spp"].value == Decimal(
        "1500.00"
    )


@pytest.mark.parametrize("status", ["partial", "unavailable"])
async def test_incomplete_source_never_returns_full_metrics(
    summary_service, save_run, status
):
    run = await save_run("orders", status=status)
    result = await summary_service.from_saved(START, {"orders": run}, as_of=TODAY)
    assert result.current.status != "complete"
    assert result.current.operational["orders_units"].value is None
    assert result.current.operational["orders_units"].reason == "incomplete_source"


async def test_partial_finance_does_not_hide_complete_order_counts(
    summary_service, loaded_runs, save_run
):
    runs = dict(loaded_runs)
    runs["finance"] = await save_run("finance", status="partial")
    result = await summary_service.from_saved(
        START, runs, previous_runs=runs, as_of=TODAY
    )
    assert result.current.status == "partial"
    assert result.current.operational["orders_units"].value == 3
    assert result.current.finance["RUB"]["revenue_before_spp"].value is None
    assert result.wow.changes["finance/RUB/revenue_before_spp"].absolute is None


async def test_unknown_operation_marks_revenue_incomplete(
    summary_service, save_run, demo
):
    rows = deepcopy(demo["datasets"]["finance"])
    rows[3]["sellerOperName"] = "Сторно продаж"
    run = await save_run("finance", rows=rows)
    result = await summary_service.from_saved(START, {"finance": run}, as_of=TODAY)
    assert result.current.status == "partial"
    assert (
        result.current.sources[-1].status == "complete"
    )  # Полная загрузка != полный расчёт.
    assert result.current.finance["RUB"]["revenue_before_spp"].value is None
    assert result.current.finance["RUB"]["net_realized_units"].value is None


async def test_invalid_price_preserves_financial_units(summary_service, save_run, demo):
    rows = deepcopy(demo["datasets"]["finance"])
    rows[3]["retailPriceWithDisc"] = "NaN"
    run = await save_run("finance", rows=rows)
    result = await summary_service.from_saved(START, {"finance": run}, as_of=TODAY)
    assert result.current.finance["RUB"]["net_realized_units"].value == 1
    assert result.current.finance["RUB"]["revenue_before_spp"].value is None


async def test_currency_groups_are_not_combined(
    summary_service, loaded_runs, save_run, demo
):
    rows = deepcopy(demo["datasets"]["finance"])
    rows[4]["currency"] = "BYN"
    runs = dict(loaded_runs)
    runs["finance"] = await save_run("finance", rows=rows)
    result = await summary_service.from_saved(
        START, runs, previous_runs=runs, as_of=TODAY
    )
    assert set(result.current.finance) == {"RUB", "BYN"}
    assert result.current.finance["RUB"]["revenue_before_spp"].value == 0
    assert result.current.finance["BYN"]["revenue_before_spp"].value == 1500
    assert result.current.finance["BYN"]["realization_to_orders_ratio"].value is None
    assert (
        result.wow.changes["finance/BYN/revenue_before_spp"].reason
        == "currency_history_unavailable"
    )


async def test_identical_duplicates_are_not_counted_twice(
    summary_service, save_run, demo
):
    rows = deepcopy(demo["datasets"]["orders"])
    rows.append(deepcopy(rows[-1]))
    run = await save_run("orders", rows=rows)
    result = await summary_service.from_saved(START, {"orders": run}, as_of=TODAY)
    assert result.current.operational["orders_units"].value == 3


async def test_changed_duplicate_is_not_silently_latest_wins(
    summary_service, save_run, demo
):
    rows = deepcopy(demo["datasets"]["orders"])
    rows.append(rows[-1] | {"lastChangeDate": "2026-12-07T10:00:00", "isCancel": True})
    run = await save_run("orders", rows=rows)
    result = await summary_service.from_saved(START, {"orders": run}, as_of=TODAY)
    assert result.current.operational["orders_units"].value is None
    assert result.current.operational["orders_units"].reason == "conflicting_duplicate"


@pytest.mark.parametrize(
    "updates",
    [
        {"mode": "live"},
        {"account_id": "other"},
        {"kind": "sales"},
        {"timezone": "UTC"},
        {"methodology_version": "unknown"},
    ],
)
async def test_incompatible_snapshots_are_not_used(summary_service, save_run, updates):
    run = await save_run("orders", **updates)
    result = await summary_service.from_saved(START, {"orders": run}, as_of=TODAY)
    assert result.current.operational["orders_units"].reason == "incompatible_source"


async def test_narrow_source_does_not_cover_full_week(summary_service, save_run):
    run = await save_run("orders", start="2026-12-01")
    result = await summary_service.from_saved(START, {"orders": run}, as_of=TODAY)
    assert result.current.operational["orders_units"].value is None


async def test_foreign_owner_cannot_read_pages_or_summary(
    wb_settings, summary_service, loaded_runs
):
    other = WBService(wb_settings, "other-owner")
    assert [p async for p in other.store.iter_pages(loaded_runs["orders"])] == []
    result = await WBWeeklySummaryService(other).from_saved(
        START, loaded_runs, as_of=TODAY
    )
    assert result.current.status == "unavailable"


async def test_missing_page_does_not_look_complete(summary_service, loaded_runs):
    import aiosqlite

    async with aiosqlite.connect(summary_service.source.store.path) as connection:
        await connection.execute(
            "DELETE FROM wb_pages WHERE run_id=? AND page=2", (loaded_runs["orders"],)
        )
        await connection.commit()
    result = await summary_service.from_saved(START, loaded_runs, as_of=TODAY)
    assert (
        result.current.operational["orders_units"].reason == "invalid_or_missing_pages"
    )


async def test_empty_finance_has_no_invented_currency(summary_service, save_run):
    runs = {
        kind: await save_run(kind, rows=[]) for kind in ("orders", "sales", "finance")
    }
    result = await summary_service.from_saved(START, runs, as_of=TODAY)
    assert result.current.operational["orders_units"].value == 0
    assert result.current.finance == {}
    assert (
        result.current.unavailable_metrics["revenue_before_spp"].reason
        == "no_financial_currency"
    )


async def test_collect_uses_three_two_week_requests(summary_service, monkeypatch):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 10, tzinfo=UTC)

    monkeypatch.setattr(summary_module, "datetime", FixedDatetime)
    original = summary_service.source.load
    requests = []

    async def record(request):
        requests.append(request)
        return await original(request)

    monkeypatch.setattr(summary_service.source, "load", record)
    result = await summary_service.collect(START)
    assert result.current.status == "complete"
    assert len(requests) == 3
    assert all(
        q.start == date(2026, 11, 23) and q.end == date(2026, 12, 6) for q in requests
    )


@pytest.mark.parametrize(
    "current,previous,absolute,percent,reason",
    [
        ("1500", "3500", "-2000.00", "-57.14", None),
        ("100", "0", "100.00", None, "zero_base"),
        ("10", "-20", "30.00", None, "negative_base"),
        ("1.005", "1.004", "0.00", "0.10", None),
    ],
)
async def test_comparison_uses_exact_values(
    current, previous, absolute, percent, reason
):
    left = metric_value("revenue_before_spp", Decimal(current), currency="RUB")
    right = metric_value("revenue_before_spp", Decimal(previous), currency="RUB")
    result = compare_metric(left, right)
    assert result.absolute == Decimal(absolute)
    assert result.percent == (None if percent is None else Decimal(percent))
    assert result.reason == reason


async def test_different_currencies_or_incomplete_metrics_cannot_compare():
    left = metric_value("revenue_before_spp", Decimal(100), currency="RUB")
    right = metric_value("revenue_before_spp", Decimal(100), currency="BYN")
    assert compare_metric(left, right).reason == "incompatible_metric"
    assert (
        compare_metric(left, left.model_copy(update={"status": "partial"})).absolute
        is None
    )


@pytest.mark.parametrize(
    "start", [date(2026, 11, 29), date(2026, 12, 7), date(2027, 1, 4)]
)
async def test_non_monday_or_unfinished_week_is_rejected(start):
    with pytest.raises(ValueError):
        iso_week_period(start, as_of=TODAY)


async def test_iso_year_boundary_and_week_53():
    period = iso_week_period(date(2020, 12, 28), as_of=TODAY)
    assert period.end == date(2021, 1, 3)
    assert year_ago_start(period.start) is None
    assert year_ago_start(date(2026, 11, 30)) == date(2025, 12, 1)


async def test_timezone_boundary_and_unknown_sale_prefix(demo):
    acc = WeekAccumulator("sales", AnalysisPeriod(start=START, end="2026-12-06"))
    rows = deepcopy(demo["datasets"]["sales"][:2])
    rows[0].update(date="2026-11-29T21:00:00Z")  # В Москве понедельник 00:00.
    rows[1].update(date="2026-12-06T21:00:00Z")  # Уже следующая неделя.
    acc.add(rows)
    source = SourceReference(kind="sales", run_id="test", status="complete")
    assert acc.metrics(source)["operational_sales_units"].value == 1
    acc.add([rows[0] | {"saleID": "X-unknown"}])
    assert acc.metrics(source)["operational_sales_units"].value is None


async def test_compare_weeks_rejects_mixed_mode(summary_service, loaded_runs):
    result = await summary_service.from_saved(
        START, loaded_runs, previous_runs=loaded_runs, as_of=TODAY
    )
    changed = result.previous.model_copy(update={"mode": "live"})
    assert compare_weeks(result.current, changed).reason == "incompatible_source"


@pytest.mark.parametrize("count", [0, -1])
async def test_average_price_undefined_with_no_positive_net_units(demo, count):
    rows = deepcopy(demo["datasets"]["finance"][3:4])
    returned = rows[0] | {
        "rrdId": 998,
        "docTypeName": "Возврат",
        "sellerOperName": "Возврат",
    }
    rows = rows + [returned] if count == 0 else [returned]
    acc = WeekAccumulator("finance", iso_week_period(START, as_of=TODAY))
    acc.add(rows)
    metrics, _ = acc.financial_metrics(
        SourceReference(kind="finance", run_id="test", status="complete")
    )
    assert metrics["RUB"]["net_realized_units"].value == count
    assert metrics["RUB"]["average_realized_price"].value is None
    assert metrics["RUB"]["average_realized_price"].status == "undefined"


async def test_weekly_money_rounds_after_sum(demo):
    rows = deepcopy(demo["datasets"]["finance"][3:5])
    for row in rows:
        row["retailPriceWithDisc"] = "0.005"
    acc = WeekAccumulator("finance", iso_week_period(START, as_of=TODAY))
    acc.add(rows)
    metrics, _ = acc.financial_metrics(
        SourceReference(kind="finance", run_id="test", status="complete")
    )
    assert metrics["RUB"]["revenue_before_spp"].value == Decimal("0.01")
    assert metrics["RUB"]["average_realized_price"].value == Decimal("0.01")


async def test_cancellation_date_does_not_move_order_to_other_week(demo):
    row = deepcopy(demo["datasets"]["orders"][0])
    row.update(
        date="2026-11-29T10:00:00", cancelDate="2026-12-01T10:00:00", isCancel=True
    )
    source = SourceReference(kind="orders", run_id="test", status="complete")
    current = WeekAccumulator("orders", iso_week_period(START, as_of=TODAY))
    current.add([row])
    previous = WeekAccumulator(
        "orders", iso_week_period(date(2026, 11, 23), as_of=TODAY)
    )
    previous.add([row])
    assert current.metrics(source)["cancelled_order_units"].value == 0
    assert previous.metrics(source)["cancelled_order_units"].value == 1


async def test_daily_financial_report_is_not_mixed_with_weekly(
    summary_service, save_run
):
    run = await save_run("finance", period="daily")
    result = await summary_service.from_saved(START, {"finance": run}, as_of=TODAY)
    assert result.current.sources[-1].reason == "incompatible_source"


async def test_mock_history_outside_coverage_is_unavailable_not_zero(
    summary_service, loaded_runs, save_run
):
    old_runs = {
        kind: await save_run(kind, rows=[], start="2025-12-01", end="2025-12-07")
        for kind in ("orders", "sales", "finance")
    }
    result = await summary_service.from_saved(
        START, loaded_runs, year_ago_runs=old_runs, as_of=TODAY
    )
    assert result.year_ago.status == "unavailable"
    assert result.year_ago.operational["orders_units"].value is None
    assert all(s.reason == "mock_period_unavailable" for s in result.year_ago.sources)
    assert result.yoy.status == "unavailable"


async def test_missing_coverage_for_legacy_mock_is_explicit(
    summary_service, loaded_runs
):
    import aiosqlite

    saved = await summary_service.source.store.get(loaded_runs["orders"])
    del saved["parameters"]["mock_coverage"]
    async with aiosqlite.connect(summary_service.source.store.path) as connection:
        await connection.execute(
            "UPDATE wb_runs SET parameters=? WHERE id=?",
            (json.dumps(saved["parameters"]), loaded_runs["orders"]),
        )
        await connection.commit()
    result = await summary_service.from_saved(START, loaded_runs, as_of=TODAY)
    assert result.current.operational["orders_units"].value is None
    assert result.current.sources[0].reason == "mock_coverage_unknown"


async def test_week_53_without_reference_has_explicit_reason(summary_service):
    result = await summary_service.from_saved(
        date(2020, 12, 28), {}, year_ago_runs={}, as_of=TODAY
    )
    assert result.year_ago is None
    assert result.yoy.reason == "no_matching_iso_week"


async def test_rounding_does_not_depend_on_global_decimal_context():
    from decimal import localcontext

    with localcontext() as context:
        context.prec = 10
        left = metric_value(
            "revenue_before_spp",
            Decimal("123456789012345678901234567890.02"),
            currency="RUB",
        )
        right = metric_value(
            "revenue_before_spp",
            Decimal("123456789012345678901234567890.01"),
            currency="RUB",
        )
        assert compare_metric(left, right).absolute == Decimal("0.01")


async def test_all_missing_sources_do_not_claim_available_comparison(summary_service):
    result = await summary_service.from_saved(START, {}, previous_runs={}, as_of=TODAY)
    assert result.current.status == "unavailable"
    assert result.wow.status == "unavailable"


async def test_bad_saved_json_is_reported_as_partial(summary_service, loaded_runs):
    import aiosqlite

    async with aiosqlite.connect(summary_service.source.store.path) as connection:
        await connection.execute(
            "UPDATE wb_pages SET body='{' WHERE run_id=? AND page=1",
            (loaded_runs["sales"],),
        )
        await connection.commit()
    result = await summary_service.from_saved(START, loaded_runs, as_of=TODAY)
    assert result.current.status == "partial"
    assert result.current.operational["operational_sales_units"].value is None


async def test_derived_prices_do_not_cross_rounding_boundary(demo):
    acc = WeekAccumulator("finance", iso_week_period(START, as_of=TODAY))
    row = deepcopy(demo["datasets"]["finance"][3])
    row["retailPriceWithDisc"] = "123456789012345678901234567890.125"
    acc.add([row, row | {"rrdId": 999}])
    metrics, _ = acc.financial_metrics(
        SourceReference(kind="finance", run_id="test", status="complete")
    )
    assert metrics["RUB"]["revenue_before_spp"].value == Decimal(
        "246913578024691357802469135780.25"
    )


async def test_invalid_expense_is_null_not_silently_omitted(
    summary_service, loaded_runs, save_run, demo
):
    rows = deepcopy(demo["datasets"]["finance"])
    rows[3]["paidStorage"] = "NaN"
    runs = dict(loaded_runs)
    runs["finance"] = await save_run("finance", rows=rows)
    result = await summary_service.from_saved(START, runs, as_of=TODAY)
    assert result.current.status == "partial"
    assert result.current.finance["RUB"]["revenue_before_spp"].value == 1500
    assert any(
        group["storage"].value is None
        for group in result.current.expense_groups["RUB"].values()
    )


@pytest.mark.parametrize("value", [0.1, True, Decimal("NaN"), Decimal("Infinity")])
async def test_output_metric_cannot_silently_accept_inexact_money(value):
    with pytest.raises(ValueError):
        metric_value("revenue_before_spp", value, currency="RUB")
