"""Проверки выбора API, официальных envelopes ЯМ и честных границ native analytics."""

import asyncio
import io
import zipfile
from datetime import date
from decimal import Decimal

import httpx
import pytest
from jsonschema.exceptions import ValidationError as SchemaError
from pydantic import ValidationError

from src.integrations.marketplaces.constants import EXCLUDED_OZON_METHODS
from src.integrations.marketplaces.contracts import validate_yandex
from src.integrations.marketplaces.mock import OzonAnalyticsMock, YandexReportsMock
from src.integrations.marketplaces.models import (
    MarketplacePlan,
    MarketplaceScope,
    NativeAnalytics,
    NativeRow,
    Window,
)
from src.integrations.marketplaces.native import (
    NativeSourceError,
    collect_mock_ozon_analytics,
    collect_mock_yandex_analytics,
    read_sales_csv_archive,
)
from src.integrations.marketplaces.planning import (
    build_marketplace_plan,
)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    async def forbidden(*args, **kwargs):
        raise AssertionError("Real network is forbidden")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)


@pytest.fixture
def window():
    return Window(start="2026-11-30", end="2026-12-06")


@pytest.fixture
def scope():
    return MarketplaceScope(
        owner_id="test-owner",
        ozon_client_id="ozon-demo",
        yandex_business_id=123,
        yandex_campaign_ids=(456,),
    )


def test_plan_month_boundaries_deduplication_and_schema_guards(scope):
    plan = build_marketplace_plan(date(2026, 11, 30), scope, as_of=date(2026, 12, 17))
    assert MarketplacePlan.model_validate_json(plan.model_dump_json()) == plan
    assert not {r.path for r in plan.requests}.intersection(EXCLUDED_OZON_METHODS)
    monthly = [
        r
        for r in plan.requests
        if r.marketplace == "yandex" and r.kind == "realization"
    ]
    assert {(r.body.year, r.body.month) for r in monthly} == {
        (2026, 11),
        (2026, 12),
        (2025, 12),
    }
    november = next(r for r in monthly if r.body.year == 2026 and r.body.month == 11)
    assert november.used_by == ("current", "previous")
    assert november.window.start == date(2026, 11, 1) and november.window.end == date(
        2026, 11, 30
    )
    assert len([r for r in plan.requests if r.kind == "accrual_types"]) == 1
    assert len([r for r in plan.requests if r.kind == "accrual_day"]) == 21
    for request in plan.requests:
        if request.schema_status == "blocked_schema":
            assert request.body is None
        if request.marketplace == "yandex":
            payload = request.body.model_dump(mode="json")
            assert "dateTimeFrom" not in payload and "dateTimeTo" not in payload
            validate_yandex(request.kind, payload)


def test_plan_preserves_selected_shops_and_week53(scope):
    scope = type(scope).model_validate(
        scope.model_dump() | {"yandex_campaign_ids": (456, 789)}
    )
    plan = build_marketplace_plan(date(2020, 12, 28), scope, as_of=date(2021, 1, 4))
    assert not any("year_ago" in r.used_by for r in plan.requests)
    shows = [r for r in plan.requests if r.kind == "shows_sales"]
    assert {r.body.campaignId for r in shows} == {456, 789}
    for request in plan.requests:
        if request.kind in {"orders", "returns", "services"}:
            assert request.body.businessId == 123 and request.body.campaignIds == (
                456,
                789,
            )
    with pytest.raises(ValueError):
        build_marketplace_plan(date(2026, 12, 14), scope, as_of=date(2026, 12, 17))


def test_official_schema_rejects_bad_generation_and_dates():
    with pytest.raises(SchemaError):
        validate_yandex(
            "shows_sales",
            {"status": "OK", "result": {"reportId": "test"}},
            response_status=200,
        )
    with pytest.raises(SchemaError):
        validate_yandex(
            "shows_sales",
            {
                "campaignId": 456,
                "dateFrom": "2026-02-31",
                "dateTo": "2026-03-01",
                "grouping": "OFFERS",
            },
        )


def test_ozon_offset_counts_and_money_do_not_become_realization(window):
    mock = OzonAnalyticsMock()
    result = asyncio.run(
        collect_mock_ozon_analytics(
            window, client_id="demo", transport=httpx.MockTransport(mock), page_size=2
        )
    )
    assert [r["offset"] for r in mock.calls] == [0, 2]
    assert sum(r.ordered_units for r in result.rows) == 4
    assert sum(r.ordered_amount_rub for r in result.rows) == Decimal("1500")
    assert (
        result.net_revenue_before_platform_discount is None
        and result.realized_units is None
    )
    assert result.status == "partial" and result.mode == "mock"
    assert NativeAnalytics.model_validate_json(result.model_dump_json()) == result


@pytest.mark.parametrize(
    "scenario,code",
    [("forbidden", "403"), ("rate_limited", "429"), ("repeat_page", "invalid_ozon")],
)
def test_ozon_failures_do_not_return_truncated_success(window, scenario, code):
    with pytest.raises(NativeSourceError, match=code):
        asyncio.run(
            collect_mock_ozon_analytics(
                window,
                client_id="demo",
                transport=httpx.MockTransport(OzonAnalyticsMock(scenario)),
                page_size=2,
            )
        )


def test_ozon_page_and_row_budgets(window):
    for limits in ({"max_pages": 1}, {"max_rows": 1}):
        with pytest.raises(NativeSourceError):
            asyncio.run(
                collect_mock_ozon_analytics(
                    window,
                    client_id="demo",
                    transport=httpx.MockTransport(OzonAnalyticsMock()),
                    page_size=2,
                    **limits,
                )
            )


def test_ozon_json_decimal_is_parsed_without_float(window):
    def transport(request):
        return httpx.Response(
            200,
            content=b'{"result":{"data":[{"dimensions":[{"id":"sku"},{"id":"2026-11-30"}],"metrics":[1,1200.01]}],"totals":[1,1200.01]}}',
        )

    result = asyncio.run(
        collect_mock_ozon_analytics(
            window, client_id="demo", transport=httpx.MockTransport(transport)
        )
    )
    assert result.rows[0].ordered_amount_rub == Decimal("1200.01")


@pytest.mark.parametrize(
    "quantity", [b"null", b'"not-a-number"', b"1e999999999", b"true", b"0.5"]
)
def test_ozon_bad_or_unbounded_counts_are_rejected(window, quantity):
    def transport(request):
        return httpx.Response(
            200,
            content=b'{"result":{"data":[{"dimensions":[{"id":"sku"},{"id":"2026-11-30"}],"metrics":['
            + quantity
            + b",100]}]}}",
        )

    with pytest.raises(NativeSourceError, match="invalid_ozon"):
        asyncio.run(
            collect_mock_ozon_analytics(
                window, client_id="demo", transport=httpx.MockTransport(transport)
            )
        )


def test_yandex_generation_polling_zip_and_different_cohorts(window):
    mock = YandexReportsMock()
    result = asyncio.run(
        collect_mock_yandex_analytics(
            window, campaign_id=456, transport=httpx.MockTransport(mock)
        )
    )
    assert result.response_count == 4 and len(mock.jobs) == 1
    assert [call[0] for call in mock.calls] == ["POST", "GET", "GET", "GET"]
    assert (
        sum(r.delivered_units for r in result.rows) == 3
    )  # from_ordered cohort sums to 1
    assert sum(r.delivered_amount_rub for r in result.rows) == Decimal("1100")
    assert sum(r.ordered_amount_rub for r in result.rows) == Decimal("1000")
    assert result.net_revenue_before_platform_discount is None
    assert NativeAnalytics.model_validate_json(result.model_dump_json()) == result


@pytest.mark.parametrize(
    "scenario",
    [
        "forbidden",
        "rate_limited",
        "failed",
        "no_data",
        "missing_column",
        "malformed_zip",
        "unexpected_host",
    ],
)
def test_yandex_errors_are_unavailable_not_zero(window, scenario):
    with pytest.raises(NativeSourceError) as caught:
        asyncio.run(
            collect_mock_yandex_analytics(
                window,
                campaign_id=456,
                transport=httpx.MockTransport(YandexReportsMock(scenario)),
            )
        )
    assert "secret=" not in str(caught.value)


def test_yandex_polling_does_not_repeat_generation(window):
    mock = YandexReportsMock("never_ready")
    with pytest.raises(NativeSourceError, match="not_ready"):
        asyncio.run(
            collect_mock_yandex_analytics(
                window,
                campaign_id=456,
                transport=httpx.MockTransport(mock),
                max_polls=3,
            )
        )
    assert len(mock.jobs) == 1 and len(mock.calls) == 4


def test_archive_budget_and_missing_sheet_are_not_silently_accepted(window):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("../outside.csv", "bad")
    with pytest.raises(NativeSourceError):
        read_sales_csv_archive(data.getvalue(), window)
    with pytest.raises(NativeSourceError, match="byte_budget"):
        read_sales_csv_archive(data.getvalue(), window, max_bytes=1)


@pytest.mark.parametrize("value", [True, 1.01, "NaN", "Infinity"])
def test_native_money_keeps_exact_contract(value):
    with pytest.raises(ValidationError):
        NativeRow(
            sku="sku", day="2026-11-30", ordered_units=1, ordered_amount_rub=value
        )


def test_live_transport_is_not_implicitly_enabled(window):
    with pytest.raises(ValueError, match="mock"):
        asyncio.run(
            collect_mock_yandex_analytics(window, campaign_id=456, transport=None)
        )
    with pytest.raises(ValueError, match="mock"):
        asyncio.run(
            collect_mock_ozon_analytics(window, client_id="demo", transport=None)
        )
