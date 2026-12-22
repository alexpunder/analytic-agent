"""Контракты актуальных вызовов и финансовых проекций маркетплейсов."""

import json
from datetime import date
from decimal import Decimal

import httpx
import pytest

from src.integrations.marketplaces.mock import OzonAnalyticsMock, YandexReportsMock
from src.integrations.marketplaces.models import Window
from src.integrations.marketplaces.native import (
    NativeSourceError,
    collect_ozon_analytics,
    collect_yandex_analytics,
)
from src.integrations.marketplaces.ozon_finance import OzonFinanceCollector
from src.integrations.marketplaces.ozon_finance_mock import OzonFinanceMock
from src.integrations.marketplaces.ozon_realization import (
    ROUTE,
    collect_ozon_realization,
)
from src.integrations.marketplaces.yandex_realization import collect_yandex_realization

pytestmark = pytest.mark.anyio
WINDOW = Window(start=date(2026, 11, 30), end=date(2026, 12, 6))


async def test_live_ozon_headers_and_single_daily_projection():
    mock = OzonAnalyticsMock()
    requests = []

    def handle(request):
        requests.append(request)
        assert request.headers["Api-Key"] == "test-only"
        assert request.headers["Client-Id"] == "123"
        assert json.loads(request.content)["dimension"] == ["day"]
        return mock(request)

    result = await collect_ozon_analytics(
        WINDOW,
        client_id="123",
        api_key="test-only",
        mode="live",
        transport=httpx.MockTransport(handle),
    )
    assert len(requests) == 1
    assert result.mode == "live" and sum(row.ordered_units for row in result.rows) == 4
    assert result.net_revenue_before_platform_discount is None


async def test_yandex_business_status_and_download_without_credentials(monkeypatch):
    async def no_wait(_):
        pass

    monkeypatch.setattr("src.integrations.marketplaces.native.asyncio.sleep", no_wait)
    mock = YandexReportsMock(api_key="test-only")
    requests = []

    def handle(request):
        requests.append(request)
        return mock(request)

    result = await collect_yandex_analytics(
        WINDOW,
        business_id=200,
        campaign_id=100,
        api_key="test-only",
        mode="live",
        download_host="reports.mock.invalid",
        transport=httpx.MockTransport(handle),
    )
    assert result.mode == "live" and len(result.rows) == 2
    assert json.loads(requests[0].content)["businessId"] == 200
    assert requests[1].method == "POST"
    assert requests[1].url.path == "/v3/businesses/200/reports/info"
    assert requests[-1].url.host == "reports.mock.invalid"
    assert "Api-Key" not in requests[-1].headers
    assert result.net_revenue_before_platform_discount is None


async def test_yandex_finance_uses_both_months_and_event_dates():
    mock = YandexReportsMock()
    months = []

    def handle(request):
        if request.url.path.endswith("goods-realization/generate"):
            months.append(json.loads(request.content)["month"])
        return mock(request)

    result = await collect_yandex_realization(
        WINDOW,
        as_of=date(2026, 12, 22),
        business_id=200,
        campaign_id=100,
        api_key="offline-mock-only",
        download_host="reports.mock.invalid",
        transport=httpx.MockTransport(handle),
        mock=True,
    )
    assert months == [11, 12]
    assert result.units == 2
    assert result.amount_after_all_discounts == Decimal("695")
    assert result.amount_at_seller_prices == Decimal("755")
    with pytest.raises(NativeSourceError, match="waiting_closed_month"):
        await collect_yandex_realization(
            WINDOW,
            as_of=date(2026, 12, 22),
            business_id=200,
            campaign_id=100,
            api_key="offline-mock-only",
            download_host="reports.mock.invalid",
            transport=httpx.MockTransport(lambda _: pytest.fail("Месяц ещё не закрыт")),
        )


async def test_ozon_live_finance_reads_accruals_without_xlsx_calls():
    mock = OzonFinanceMock(WINDOW.start, api_key="test-only")
    paths = []

    def handle(request):
        paths.append(request.url.path)
        assert request.headers["Api-Key"] == "test-only"
        return mock(request)

    result = await OzonFinanceCollector(
        "test-account",
        httpx.MockTransport(handle),
        api_key="test-only",
    ).collect(WINDOW)
    assert result.mode == "live" and len(result.accruals) == 4
    assert set(paths) == {"/v1/finance/accrual/by-day", "/v1/finance/accrual/types"}
    assert result.net_revenue_before_platform_discount is None
    assert not result.files


async def test_ozon_uses_seller_price_of_delivered_goods_minus_returns():
    mock = OzonFinanceMock(WINDOW.start, api_key="test-only")
    seen = []

    def handle(request):
        assert request.url.path == ROUTE
        seen.append(date(**json.loads(request.content)))
        return mock(request)

    result = await collect_ozon_realization(
        WINDOW,
        as_of=date(2026, 12, 22),
        client_id="test-account",
        api_key="test-only",
        transport=httpx.MockTransport(handle),
    )
    assert len(set(seen)) == 7
    assert result.units == 1
    assert result.revenue == Decimal(120)
