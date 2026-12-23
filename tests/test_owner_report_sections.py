"""Независимые бизнес-ожидания сборки OR-003, без сети, модели и UI."""

import asyncio
from datetime import UTC, datetime
from decimal import Decimal, localcontext

import httpx
import pytest
from pydantic import ValidationError

from src.integrations.onec.channels import ChannelService
from src.integrations.onec.config import OneCSettings
from src.integrations.onec.retail import RetailService
from src.integrations.wildberries.config import WBSettings
from src.integrations.wildberries.service import WBService
from src.integrations.wildberries.summary import WBWeeklySummaryService
from src.reports.owners.archive_view import active_report_view
from src.reports.owners.blueprint import create_empty_report
from src.reports.owners.constants import ChannelId, SectionId
from src.reports.owners.inputs import DemoInputs
from src.reports.owners.mock import load_demo_inputs
from src.reports.owners.models import ChannelRow, OwnerReport, OwnerReportRequest
from src.reports.owners.sections import build_owner_report

NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)


def test_archived_marketplace_placeholder_is_hidden_without_a_binding(inputs_factory):
    report = build_owner_report(inputs_factory(), created_at=NOW)
    market = section(report, "marketplaces")
    market = market.model_copy(
        update={
            "payload": market.payload.model_copy(
                update={
                    "rows": (
                        *market.payload.rows,
                        ChannelRow(channel=ChannelId.LAMODA),
                    ),
                }
            ),
        }
    )
    legacy = report.model_copy(
        update={
            "sections": tuple(
                market if item.id == SectionId.MARKETPLACES else item
                for item in report.sections
            ),
        }
    )
    projected = active_report_view(legacy)
    assert OwnerReport.model_validate(projected.model_dump()) == report


@pytest.fixture
def inputs_factory(tmp_path, monkeypatch):
    async def no_network(*args, **kwargs):
        raise AssertionError("Live transport forbidden")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", no_network)
    one = OneCSettings(
        _env_file=None,
        enabled=True,
        mode="mock",
        database_id="demo-base",
        db_path=tmp_path / "onec.sqlite3",
    )
    wb = WBSettings(
        _env_file=None,
        enabled=True,
        mode="mock",
        account_id="demo-wb",
        db_path=tmp_path / "wb.sqlite3",
        mock_scenario="normal",
        max_retries=0,
    )
    services = {
        "wb": WBWeeklySummaryService(WBService(wb, "owner")),
        "retail": RetailService(one, "owner"),
        "channels": ChannelService(one, "owner"),
    }

    def factory(scenario="full_demo", profile="normalized_stub", **request_changes):
        request = OwnerReportRequest(
            week_start="2026-11-30", demo_scenario=scenario, **request_changes
        )
        context = create_empty_report(request, owner_id="owner", created_at=NOW).context
        return asyncio.run(
            load_demo_inputs(context, **services, now=NOW, marketplace_profile=profile)
        )

    return factory


def section(report, id_):
    return next(s for s in report.sections if s.id == id_)


def metric(series, key):
    return next(s for s in series if s.current.definition_id == key)


def rewrite_channel(inputs, domain, update, role="current"):
    """Править именно нормализованный контракт с повторной валидацией всего bundle."""
    data = inputs.model_dump(mode="python")
    bindings = {b.key: b.domain for b in inputs.context.bindings}
    start = getattr(inputs.context.periods, role).start
    target = next(
        r
        for r in data["channels"]
        if bindings[r["source"]["binding_key"]] == domain
        and r["source"]["period"]["start"] == start
    )
    update(target)
    return DemoInputs.model_validate(data)


def test_full_report_independent_totals_and_exact_roundtrip(inputs_factory):
    report = build_owner_report(
        inputs_factory(), created_at=NOW, report_id="test-report"
    )
    assert OwnerReport.model_validate_json(report.model_dump_json()) == report
    assert len(report.sections) == 7
    assert report.status == "ready" and report.data_status == "partial"
    assert report.business_verified is False
    summary = section(report, "summary").payload
    assert metric(summary.series, "revenue").current.value == Decimal("10700.10")
    assert metric(summary.series, "cost").current.value == Decimal("4550")
    assert metric(summary.series, "gross_margin").current.value == Decimal("6150.10")
    assert metric(summary.series, "operating_profit").current.value is None
    wow = metric(summary.comparable_previous, "revenue")
    # WB reference_totals: предыдущая неделя 3500, текущая 1500 (нетто возврата).
    assert wow.previous.value == Decimal("11400.10")
    assert wow.previous_change.absolute == Decimal("-700")
    assert wow.previous_change.percent == Decimal("-6.14")
    yoy = metric(summary.comparable_year_ago, "revenue")
    assert yoy.year_ago.value == Decimal("7900.10")
    assert yoy.year_ago_change.absolute == Decimal("2800")
    assert yoy.year_ago_change.percent == Decimal("35.44")
    assert {s.origin for s in report.sources} >= {
        "computed_from_mock",
        "synthetic_stub",
    }


def test_retail_returns_certificates_and_joined_products(inputs_factory):
    report = build_owner_report(inputs_factory(), created_at=NOW)
    retail = section(report, "retail").payload
    assert metric(retail.series, "revenue").current.value == Decimal("1600.10")
    assert metric(retail.series, "sale_checks").current.value == 2
    assert metric(retail.series, "units").current.value == 2
    assert metric(retail.series, "average_check").current.value == Decimal("800.05")
    assert set(retail.comparable_store_ids) == {"store-a", "store-b"}
    assert metric(retail.comparable_year_ago, "revenue").current.value == Decimal(
        "1600.10"
    )
    products = section(report, "production_products").payload.retail_online_top
    assert [(r.entity.id, r.series[0].current.value) for r in products] == [
        ("demo-candle-a", Decimal("1800.10")),
        ("demo-diffuser-b", Decimal("1000")),
    ]
    assert products[0].series[0].previous.value == Decimal("1600.10")


def test_production_uses_separate_period_labor_and_weighted_totals(inputs_factory):
    report = build_owner_report(inputs_factory(), created_at=NOW)
    production = section(report, "production_products").payload
    expected = {
        "output_units": "175",
        "hours": "23",
        "productivity": "7.61",
        "estimated_labor": "6300",
        "labor_per_item": "36",
    }
    assert {s.current.definition_id: s.current.value for s in production.series} == {
        k: Decimal(v) for k, v in expected.items()
    }
    assert metric(production.series, "estimated_labor").previous.value == Decimal(
        "5470"
    )
    assert metric(production.series, "estimated_labor").year_ago.value == Decimal(
        "4380"
    )
    areas = {r.entity.id: r for r in production.areas}
    assert sorted(
        metric(r.series, "productivity").current.value for r in areas.values()
    ) == [Decimal("5"), Decimal("6.25"), Decimal("10")]


@pytest.mark.parametrize(
    "scenario,expected",
    [
        ("missing_source", "cost_source_not_complete"),
        ("partial_data", "source_not_complete"),
        ("incompatible_definition", "incompatible_definition"),
    ],
)
def test_incomplete_inputs_do_not_produce_complete_totals(
    inputs_factory, scenario, expected
):
    report = build_owner_report(inputs_factory(scenario), created_at=NOW)
    payload = section(report, "summary").payload
    key = "cost" if scenario == "missing_source" else "revenue"
    point = metric(payload.series, key).current
    assert point.value is None and point.reason == expected
    if scenario == "missing_source":
        assert metric(payload.series, "revenue").current.value == Decimal("10700.10")
        assert metric(payload.series, "gross_margin").current.value is None


def test_zero_base_absolute_known_but_percent_undefined(inputs_factory):
    report = build_owner_report(inputs_factory("zero_base"), created_at=NOW)
    row = next(
        r for r in section(report, "marketplaces").payload.rows if r.channel == "ozon"
    )
    revenue = metric(row.series, "revenue")
    assert revenue.previous.value == 0
    assert revenue.previous_change.absolute == Decimal("1200")
    assert revenue.previous_change.percent is None
    assert revenue.previous_change.reason == "zero_base"
    assert metric(row.series, "average_price").previous.value is None


def test_marketplace_period_flows_and_missing_order_value(inputs_factory):
    report = build_owner_report(inputs_factory(), created_at=NOW)
    row = next(
        r for r in section(report, "marketplaces").payload.rows if r.channel == "ozon"
    )
    ratio = metric(row.series, "realization_to_orders")
    assert ratio.current.value == Decimal("75")
    assert ratio.previous.value == Decimal("66.67")
    assert metric(row.series, "orders_value").current.reason == "metric_missing"


def test_native_profile_remains_partial_without_financial_inference(inputs_factory):
    report = build_owner_report(
        inputs_factory(profile="native_analytics_mock"), created_at=NOW
    )
    assert (
        metric(section(report, "summary").payload.series, "revenue").current.value
        is None
    )
    for row in section(report, "marketplaces").payload.rows:
        if row.channel in ("ozon", "yandex"):
            assert all(s.current.value is None for s in row.series)


def test_overlap_canonical_events_blocks_sum_even_with_different_native_ids(
    inputs_factory,
):
    inputs = inputs_factory()
    retail = next(
        r
        for r in inputs.channels
        if r.data
        and r.data.domain == "retail"
        and r.data.period == inputs.context.periods.current
    )
    canonical = retail.data.coverage.events[0].canonical_id

    def overlap(row):
        row["data"]["coverage"]["events"][0]["canonical_id"] = canonical

    changed = rewrite_channel(inputs, "online", overlap)
    report = build_owner_report(changed, created_at=NOW)
    point = metric(section(report, "summary").payload.series, "revenue").current
    assert point.value is None and point.reason == "economic_events_overlap"
    assert not section(report, "production_products").payload.retail_online_top


def test_comparison_composition_is_separate_from_total(inputs_factory):
    data = inputs_factory().model_dump(mode="python")
    data["comparable_channels"]["year_ago"] = (
        "retail",
        "online",
        "wholesale",
        "golden_apple",
        "wb",
    )
    report = build_owner_report(DemoInputs.model_validate(data), created_at=NOW)
    payload = section(report, "summary").payload
    assert metric(payload.series, "revenue").current.value == Decimal("10700.10")
    yoy = metric(payload.comparable_year_ago, "revenue")
    assert yoy.current.value == Decimal("8600.10")
    assert yoy.year_ago.value == Decimal("6700.10")
    assert yoy.year_ago_change.absolute == Decimal("1900")


def test_missing_labor_preserves_output_and_missing_sku_blocks_top(inputs_factory):
    data = inputs_factory().model_dump(mode="python")
    current = data["context"]["periods"]["current"]["start"]
    data["labor"] = tuple(
        r for r in data["labor"] if r["data"]["period"]["start"] != current
    )
    data["sku_map"]["data"]["links"] = data["sku_map"]["data"]["links"][1:]
    report = build_owner_report(DemoInputs.model_validate(data), created_at=NOW)
    production = section(report, "production_products")
    assert metric(production.payload.series, "output_units").current.value == Decimal(
        "175"
    )
    assert metric(production.payload.series, "hours").current.value is None
    assert not production.payload.retail_online_top
    assert "sku_unmapped_or_currency_mismatch" in production.limitations


def test_fact_references_numeric_claims_and_isolation_from_decimal_context(
    inputs_factory,
):
    inputs = inputs_factory()
    normal = build_owner_report(inputs, created_at=NOW, report_id="stable")
    with localcontext() as context:
        context.prec = 6
        actual = build_owner_report(inputs, created_at=NOW, report_id="stable")
        assert context.prec == 6
    assert actual == normal
    metrics = {
        m.id: m
        for section_ in actual.sections
        for s in section_.metric_series()
        for m in (s.current, s.previous, s.year_ago)
        if m
    }
    facts = [fact for s in actual.sections for fact in s.facts]
    assert facts
    for fact in facts:
        assert {r.metric_id for r in fact.metrics} <= metrics.keys()
        if fact.kind == "observation":
            assert all(metrics[r.metric_id].value is not None for r in fact.metrics)


def test_diagnostic_expenses_preserve_groups_and_do_not_create_profit(inputs_factory):
    report = build_owner_report(inputs_factory(), created_at=NOW)
    payload = section(report, "marketplaces").payload
    wb = [s.current for s in payload.expense_series if s.current.channel == "wb"]
    assert sum(
        m.value for m in wb if m.definition_id == "expense_logistics"
    ) == Decimal("90")
    assert sum(m.value for m in wb if m.definition_id == "expense_storage") == Decimal(
        "50"
    )
    economics = section(report, "channel_economics").payload
    assert all(
        metric(r.series, "operating_profit").current.value is None
        for r in economics.rows
    )


@pytest.mark.parametrize(
    "mutation,reason",
    [
        ("currency", "unsupported_currency"),
        ("coverage", "economic_coverage_missing"),
        ("version", "coverage_versions_differ"),
    ],
)
def test_unsupported_joins_keep_values_unknown(inputs_factory, mutation, reason):
    def update(row):
        if mutation == "currency":
            next(m for m in row["data"]["metrics"] if m["key"] == "revenue")[
                "currency"
            ] = "USD"
        elif mutation == "coverage":
            row["data"]["coverage"] = None
        else:
            row["data"]["coverage"]["version"] = "another-coverage-version"

    report = build_owner_report(
        rewrite_channel(inputs_factory(), "online", update), created_at=NOW
    )
    point = metric(section(report, "summary").payload.series, "revenue").current
    assert point.value is None and point.reason == reason


@pytest.mark.parametrize("mutation", ["duplicate", "missing", "basis"])
def test_cost_requires_exact_event_coverage_and_approved_basis(
    inputs_factory, mutation
):
    data = inputs_factory().model_dump(mode="python")
    start = data["context"]["periods"]["current"]["start"]
    result = next(r for r in data["costs"] if r["data"]["period"]["start"] == start)
    row = next(r for r in result["data"]["rows"] if r["domain"] == "online")
    if mutation == "duplicate":
        row["economic_event_ids"] += (row["economic_event_ids"][0],)
    elif mutation == "missing":
        row["economic_event_ids"] = ()
    else:
        row["basis_id"] = "rask-cost-unsupported"
    report = build_owner_report(DemoInputs.model_validate(data), created_at=NOW)
    payload = section(report, "summary").payload
    assert metric(payload.series, "revenue").current.value == Decimal("10700.10")
    assert metric(payload.series, "cost").current.value is None
    assert metric(payload.series, "gross_margin").current.value is None


def test_unknown_active_stores_and_closed_store_not_comparable(inputs_factory):
    inputs = inputs_factory()
    changed = rewrite_channel(
        inputs,
        "retail",
        lambda r: r["data"].update(active_store_ids=("store-a",)),
        role="year_ago",
    )
    report = build_owner_report(changed, created_at=NOW)
    payload = section(report, "retail").payload
    assert payload.comparable_store_ids == ("store-a",)
    assert metric(payload.comparable_year_ago, "revenue").current.value == Decimal(
        "1100.10"
    )
    assert metric(payload.series, "revenue").year_ago.value == Decimal("1600.10")
    unknown = rewrite_channel(
        inputs,
        "retail",
        lambda r: r["data"].update(active_store_ids=None),
        role="year_ago",
    )
    payload = section(build_owner_report(unknown, created_at=NOW), "retail").payload
    assert metric(payload.comparable_year_ago, "revenue").current.value is None
    assert metric(payload.series, "revenue").current.value == Decimal("1600.10")


def test_incomplete_history_is_not_zero_and_partial_top_is_not_ranked(inputs_factory):
    def update(row):
        row["source"]["data_status"] = "partial"
        row["source"]["limitations"] = ("missing_page",)

    inputs = rewrite_channel(inputs_factory(), "online", update, role="previous")
    report = build_owner_report(inputs, created_at=NOW)
    wow = metric(section(report, "summary").payload.comparable_previous, "revenue")
    assert wow.current.value == Decimal("10700.10")
    assert wow.previous.value is None and wow.previous_change.absolute is None
    products = section(report, "production_products").payload.retail_online_top
    assert products and all(row.series[0].previous.value is None for row in products)


def test_zero_hours_and_negative_base_are_distinct_from_missing_input(inputs_factory):
    from src.reports.owners.calculations import compare, rounded

    data = inputs_factory().model_dump(mode="python")
    start = data["context"]["periods"]["current"]["start"]
    labor = next(r for r in data["labor"] if r["data"]["period"]["start"] == start)
    for row in labor["data"]["rows"]:
        row["hours"] = Decimal(0)
    report = build_owner_report(DemoInputs.model_validate(data), created_at=NOW)
    production = section(report, "production_products").payload
    assert metric(production.series, "hours").current.value == 0
    assert metric(production.series, "estimated_labor").current.value == 0
    assert (
        metric(production.series, "productivity").current.reason == "zero_denominator"
    )
    wow = metric(section(report, "summary").payload.comparable_previous, "revenue")
    current = wow.current.model_copy(update={"value": Decimal("-50")})
    previous = wow.previous.model_copy(update={"value": Decimal("-100")})
    assert compare(current, previous).percent == Decimal("50")
    assert rounded(Decimal("0.005")) == Decimal("0.01")
    assert rounded(Decimal("-0.005")) == Decimal("-0.01")


def test_no_yoy_and_iso_week53_never_substitute_week52(inputs_factory):
    inputs = inputs_factory(include_yoy=False)
    report = build_owner_report(inputs, created_at=NOW)
    assert not section(report, "summary").payload.comparable_year_ago
    data = inputs.model_dump(mode="python")
    context = create_empty_report(
        OwnerReportRequest(week_start="2026-12-28"),
        owner_id="owner",
        created_at=datetime(2027, 1, 5, tzinfo=UTC),
    ).context
    old_periods = inputs.context.periods
    for group in ("channels", "costs", "labor"):
        for result in data[group]:
            old_start = result["source"]["period"]["start"]
            role = "current" if old_start == old_periods.current.start else "previous"
            new_period = getattr(context.periods, role).model_dump(mode="python")
            result["source"]["period"] = new_period
            if result["data"] is not None:
                result["data"]["period"] = new_period
    data["context"] = context.model_dump(mode="python") | {
        "bindings": data["context"]["bindings"]
    }
    # Проверка сборщика с перенесёнными неделями, не API-истории.
    report = build_owner_report(DemoInputs.model_validate(data), created_at=NOW)
    assert report.context.periods.year_ago is None
    assert not section(report, "summary").payload.comparable_year_ago
    assert all(
        s.year_ago is None
        for section_ in report.sections
        for s in section_.metric_series()
    )


def test_builder_has_no_source_io_after_loading(inputs_factory, monkeypatch):
    import aiosqlite

    inputs = inputs_factory()

    def forbidden(*args, **kwargs):
        raise AssertionError("Builder must not connect to SQLite or refresh sources")

    monkeypatch.setattr(aiosqlite, "connect", forbidden)
    monkeypatch.setattr(RetailService, "collect", forbidden)
    monkeypatch.setattr(WBWeeklySummaryService, "collect", forbidden)
    assert build_owner_report(inputs, created_at=NOW).status == "ready"


def test_cost_and_labor_periods_cannot_silently_overwrite_each_other(inputs_factory):
    inputs = inputs_factory()
    for group in ("costs", "labor"):
        data = inputs.model_dump(mode="python")
        first, second = data[group][:2]
        second["source"]["period"] = first["source"]["period"]
        second["data"]["period"] = first["data"]["period"]
        with pytest.raises(ValidationError, match=f"{group}_periods"):
            DemoInputs.model_validate(data)
    data = inputs.model_dump(mode="python")
    result = data["costs"][0]
    result["source"].update(
        period=None,
        origin="unavailable",
        data_status="unavailable",
        limitations=("no_period",),
    )
    result["data"] = None
    with pytest.raises(ValidationError, match="costs"):
        DemoInputs.model_validate(data)
