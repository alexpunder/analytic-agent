"""Офлайн-контракт providers: полные входы, явная синтетика и согласованность фикстуры."""

import asyncio
import json
from datetime import UTC, datetime, timezone
from decimal import Decimal

import httpx
import pytest
from pydantic import ValidationError

from src.integrations.onec.channels import ChannelService
from src.integrations.onec.config import OneCSettings
from src.integrations.onec.retail import RetailService
from src.integrations.wildberries.config import WBSettings
from src.integrations.wildberries.service import WBService
from src.integrations.wildberries.summary import WBWeeklySummaryService
from src.reports.owners.adapters import OneCChannelProvider, WBProvider
from src.reports.owners.blueprint import create_empty_report
from src.reports.owners.inputs import DemoInputs, InputMetric
from src.reports.owners.mock import bind_demo_sources, load_demo_inputs, load_fixture
from src.reports.owners.models import OwnerReportRequest, ReportContext

NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)


@pytest.fixture
def services(tmp_path, monkeypatch):
    async def no_network(*args, **kwargs):
        raise AssertionError("Real HTTP transport is forbidden in mock tests")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", no_network)
    one = OneCSettings(
        _env_file=None,
        enabled=True,
        mode="mock",
        database_id="synthetic-test",
        db_path=tmp_path / "onec.sqlite3",
    )
    wb = WBSettings(
        _env_file=None,
        enabled=True,
        mode="mock",
        account_id="wb-test",
        db_path=tmp_path / "wb.sqlite3",
        mock_scenario="normal",
        max_retries=0,
    )
    return {
        "wb": WBWeeklySummaryService(WBService(wb, "test-owner")),
        "retail": RetailService(one, "test-owner"),
        "channels": ChannelService(one, "test-owner"),
    }


def make_context(scenario="full_demo", **changes):
    request = OwnerReportRequest.model_validate(
        {"week_start": "2026-11-30", "demo_scenario": scenario} | changes
    )
    return create_empty_report(request, owner_id="test-owner", created_at=NOW).context


def load(services, scenario="full_demo", **changes):
    return asyncio.run(
        load_demo_inputs(make_context(scenario, **changes), **services, now=NOW)
    )


def select(bundle, domain, role="current"):
    period = getattr(bundle.context.periods, role)
    return next(
        r
        for r in bundle.channels
        if bundle.context.bindings
        and next(
            b.domain for b in bundle.context.bindings if b.key == r.source.binding_key
        )
        == domain
        and r.source.period.start == period.start
    )


def values(result):
    return {m.key: m.value for m in result.data.metrics}


def test_full_inputs_exact_roundtrip_and_explicit_origins(services):
    bundle = load(services)
    assert DemoInputs.model_validate_json(bundle.model_dump_json()) == bundle
    assert len(bundle.channels) == 27 and len(bundle.costs) == len(bundle.labor) == 3
    assert select(bundle, "wb").source.origin == "computed_from_mock"
    assert select(bundle, "wb", "year_ago").source.origin == "synthetic_stub"
    assert select(bundle, "online", "previous").source.origin == "synthetic_stub"
    assert select(bundle, "ozon").source.origin == "synthetic_stub"
    for role in ("current", "previous", "year_ago"):
        lamoda = select(bundle, "lamoda", role)
        assert (
            lamoda.data is None
            and lamoda.source.origin == "unavailable"
            and lamoda.source.limitations
        )
    assert bundle.sku_map.data.version == "owners-demo-sku-v1"
    assert values(select(bundle, "retail"))["revenue"] == Decimal("1600.10")
    assert values(select(bundle, "wb"))["revenue"] == Decimal("1500.00")

    # Деньги в JSON — строки; в сохраняемом дереве нет float.
    def assert_no_float(value):
        assert not isinstance(value, float)
        if isinstance(value, dict):
            for item in value.values():
                assert_no_float(item)
        elif isinstance(value, list):
            for item in value:
                assert_no_float(item)

    assert_no_float(json.loads(bundle.model_dump_json()))


def test_complete_inputs_keep_all_products_and_client_rows(services):
    bundle = load(services)
    wholesale = select(bundle, "wholesale")
    assert len(wholesale.data.products) == 6
    assert len([e for e in wholesale.data.entities if e.entity.kind == "buyer"]) == 6
    assert sum(p.revenue for p in wholesale.data.products) == Decimal("2100")

    async def check_projection():
        original = await services["channels"].get(wholesale.source.snapshot_id)
        assert original.truncated and len(original.products) == 5
        raw, policy = await services["channels"].get_inputs(original.snapshot_id)
        assert len(raw.lines) > len(original.products)
        assert policy.buyer_ids

    asyncio.run(check_projection())
    retail = select(bundle, "retail")
    assert sum(p.revenue for p in retail.data.products) == Decimal("1400.10")
    assert values(retail)["revenue"] == Decimal(
        "1600.10"
    )  # coffee включена только в общую выручку


def test_declared_events_costs_and_sku_mapping_agree(services):
    bundle = load(services)
    for role in ("current", "previous", "year_ago"):
        period = getattr(bundle.context.periods, role)
        covered = []
        for channel in bundle.expected_channels:
            data = select(bundle, channel, role).data
            assert data.coverage and set(data.native_event_ids) == {
                e.native_id for e in data.coverage.events
            }
            covered.extend(e.canonical_id for e in data.coverage.events)
        assert len(covered) == len(set(covered))
        cost = next(r.data for r in bundle.costs if r.data.period == period)
        assert {r.domain for r in cost.rows} == set(bundle.expected_channels)
        for row in cost.rows:
            assert set(row.economic_event_ids) == {
                e.canonical_id
                for e in select(bundle, row.domain, role).data.coverage.events
            }
    sku = {(r.domain, r.product_id): r.canonical_id for r in bundle.sku_map.data.links}
    totals = {}
    for domain in ("retail", "online"):
        for product in select(bundle, domain).data.products:
            canonical = sku[domain, product.product_id]
            totals[canonical] = totals.get(canonical, Decimal(0)) + product.revenue
    assert totals == {
        "demo-candle-a": Decimal("1800.10"),
        "demo-diffuser-b": Decimal("1000.00"),
    }


@pytest.mark.parametrize(
    "scenario",
    ["missing_source", "partial_data", "zero_base", "incompatible_definition"],
)
def test_edge_scenarios_are_visible_and_independent(services, scenario):
    bundle = load(services, scenario)
    assert DemoInputs.model_validate_json(bundle.model_dump_json()) == bundle
    assert values(select(bundle, "retail"))["revenue"] == Decimal("1600.10")
    if scenario == "missing_source":
        assert (
            bundle.costs[0].data is None
            and bundle.costs[0].source.data_status == "unavailable"
        )
        assert all(r.data is not None for r in bundle.labor)
    elif scenario == "partial_data":
        result = select(bundle, "online")
        assert (
            result.source.data_status == "partial"
            and result.source.origin == "synthetic_stub"
        )
        assert all(m.value is None and m.reason for m in result.data.metrics)
        assert not result.data.products
    elif scenario == "zero_base":
        previous = select(bundle, "ozon", "previous")
        assert (
            values(previous)["revenue"] == 0
            and values(previous)["average_price"] is None
        )
        assert not previous.data.coverage.events
        row = next(row for row in bundle.costs[1].data.rows if row.domain == "ozon")
        assert row.cost == 0 and not row.economic_event_ids
    else:
        current = next(
            m for m in select(bundle, "yandex").data.metrics if m.key == "revenue"
        )
        previous = next(
            m
            for m in select(bundle, "yandex", "previous").data.metrics
            if m.key == "revenue"
        )
        assert current.semantic_id != previous.semantic_id


def test_without_yoy_does_not_invent_history(services):
    bundle = load(services, include_yoy=False)
    assert len(bundle.channels) == 18 and len(bundle.costs) == len(bundle.labor) == 2
    assert bundle.context.periods.year_ago is None
    assert bundle.comparable_channels.year_ago is None


def test_scopes_and_bindings_checked_before_collection(services, monkeypatch):
    context = bind_demo_sources(make_context(), **services)

    async def forbidden(*args, **kwargs):
        raise AssertionError("collect must not be called after invalid scope")

    monkeypatch.setattr(services["wb"], "collect", forbidden)
    bad = ReportContext.model_validate(context.model_dump() | {"owner_id": "another"})
    with pytest.raises(ValueError, match="scope"):
        asyncio.run(WBProvider(services["wb"], "current").load(bad))
    doc = context.model_dump()
    doc["bindings"][0]["scope_id"] = "another"
    with pytest.raises(ValueError, match="привязки"):
        bind_demo_sources(ReportContext.model_validate(doc), **services)


def test_unsupported_week_and_disabled_integration_do_not_load(services, monkeypatch):
    async def forbidden(*args, **kwargs):
        raise AssertionError("no collection allowed")

    monkeypatch.setattr(services["retail"], "collect", forbidden)
    with pytest.raises(ValueError, match="2026-11-30"):
        load(services, week_start="2026-11-23")
    services["retail"].settings.enabled = False
    with pytest.raises(ValueError, match="включены"):
        load(services)


def test_foreign_channel_inputs_not_readable(services):
    async def run():
        result = await services["channels"].collect(
            "wholesale", make_context().request.week_start
        )
        foreign = ChannelService(services["channels"].settings, "foreign")
        assert await foreign.get_inputs(result.snapshot_id) is None

    asyncio.run(run())


def test_wb_preserves_diagnostic_expenses_and_saved_runs(services):
    bundle = load(services)
    result = select(bundle, "wb")
    assert result.data.expenses and {e.kind for e in result.data.expenses} >= {
        "storage",
        "acquiring",
        "logistics",
    }

    async def check():
        primary = await services["wb"].source.store.get(result.source.snapshot_id)
        assert primary
        assert (
            datetime.fromisoformat(primary["result"]["retrieved_at"])
            == result.source.retrieved_at
        )
        for run in result.data.upstream_ids:
            saved = await services["wb"].source.store.get(run)
            assert saved and saved["status"] == "complete"

    asyncio.run(check())
    assert (
        select(bundle, "ozon").data.expenses and select(bundle, "yandex").data.expenses
    )


def test_current_wb_error_is_not_replaced_with_stub_numbers(services):
    services["wb"].source.settings.mock_scenario = "forbidden"
    bundle = load(services)
    current = select(bundle, "wb")
    assert current.data is None and current.source.data_status == "unavailable"
    assert current.source.binding_key == "wb"  # остаётся реальная ошибка mock-адаптера
    assert bundle.costs[0].source.data_status == "partial"  # нет покрытия событий WB
    assert values(select(bundle, "retail"))["revenue"] == Decimal("1600.10")


def test_live_mode_and_unsupported_policy_are_not_silently_overridden(services):
    services["wb"].source.settings.mode = "live"
    with pytest.raises(ValueError, match="live"):
        load(services)
    services["wb"].source.settings.mode = "mock"
    doc = make_context().model_dump()
    doc["policy"]["exclude_gift_certificates"] = False
    with pytest.raises(ValueError, match="demo-политика"):
        asyncio.run(
            load_demo_inputs(ReportContext.model_validate(doc), **services, now=NOW)
        )


def test_budget_does_not_truncate_to_complete(services):
    context = ReportContext.model_validate(
        make_context().model_dump() | {"max_source_rows": 1}
    )
    with pytest.raises(ValueError, match="бюджет"):
        asyncio.run(load_demo_inputs(context, **services, now=NOW))


def test_fixture_rejects_float_and_duplicate_mapping():
    fixture = load_fixture()
    assert fixture.version and fixture.anchor.isoformat() == "2026-11-30"
    doc = fixture.model_dump()
    doc["costs"]["current"]["wb"] = 1.5
    with pytest.raises(ValidationError):
        type(fixture).model_validate(doc)
    doc = fixture.sku_map.model_dump()
    doc["links"] *= 2
    with pytest.raises(ValidationError):
        type(fixture.sku_map).model_validate(doc)


def test_native_marketplace_profile_keeps_financial_gaps_explicit(services):
    bundle = asyncio.run(
        load_demo_inputs(
            make_context(),
            **services,
            now=NOW,
            marketplace_profile="native_analytics_mock",
        )
    )
    assert DemoInputs.model_validate_json(bundle.model_dump_json()) == bundle
    for role in ("current", "previous", "year_ago"):
        for domain in ("ozon", "yandex"):
            result = select(bundle, domain, role)
            assert (
                result.source.origin == "computed_from_mock"
                and result.source.data_status == "partial"
            )
            assert result.data.operational_input.rows
            assert (
                values(result)["revenue"] is None
                and values(result)["realized_units"] is None
            )
            assert result.data.coverage is None
            if domain == "ozon":
                assert result.data.financial_input.source_complete
                assert (
                    result.data.financial_input.accruals
                    and result.data.financial_input.files
                )
                assert (
                    result.data.financial_input.net_revenue_before_platform_discount
                    is None
                )
    assert all(r.source.data_status == "partial" for r in bundle.costs)
    doc = bundle.model_dump(mode="json")
    next(
        r["data"]["financial_input"]
        for r in doc["channels"]
        if r["data"] and r["data"]["financial_input"]
    )["client_id"] = "another-client"
    with pytest.raises(ValidationError):
        DemoInputs.model_validate(doc)
    assert values(select(bundle, "retail"))["revenue"] == Decimal("1600.10")


def test_unknown_native_profile_or_compound_scenario_is_rejected(services):
    with pytest.raises(ValueError, match="профиль"):
        asyncio.run(
            load_demo_inputs(
                make_context(), **services, now=NOW, marketplace_profile="unknown"
            )
        )
    with pytest.raises(ValueError, match="full_demo"):
        asyncio.run(
            load_demo_inputs(
                make_context("zero_base"),
                **services,
                now=NOW,
                marketplace_profile="native_analytics_mock",
            )
        )
