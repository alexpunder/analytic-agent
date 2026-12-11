"""Проверки HTTP-контракта и пагинации пяти методов без рабочего кабинета."""

import json
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
import pytest

from src.integrations.wildberries import client as client_module
from src.integrations.wildberries.client import WBClient, WBError
from src.integrations.wildberries.contracts import validate_response
from src.integrations.wildberries.mock import WBMock, timestamp
from src.integrations.wildberries.models import WBRequest

pytestmark = pytest.mark.anyio


def query(kind="finance", **kwargs):
    return WBRequest(
        kind=kind, start=date(2026, 11, 23), end=date(2026, 12, 6), **kwargs
    )


@pytest.mark.parametrize(
    "kind,report_id,rows,pages",
    [
        ("finance", None, 12, 6),
        ("reports", None, 2, 1),
        ("report_details", 9002, 7, 4),
        ("orders", None, 7, 4),
        ("sales", None, 6, 3),
    ],
)
async def test_all_methods_paginate_and_use_official_contract(
    wb_settings, install_transport, kind, report_id, rows, pages
):
    requests = install_transport()
    async with WBClient(wb_settings) as client:
        received = [p async for p in client.pages(query(kind, report_id=report_id))]
        active_http = client.http
    assert active_http.is_closed
    assert client.http is None
    assert len(received) == pages
    assert sum(len(p.rows) for p in received) == rows
    assert len(requests) == pages + 1  # Пустая страница/204 подтверждает завершение.
    for page in received:
        validate_response(kind, page.rows)
        assert json.loads(page.body, parse_float=Decimal) == page.rows
    assert all(r.headers["Authorization"] == "mock-only" for r in requests)
    if kind in ("finance", "report_details"):
        cursors = [json.loads(r.content)["rrdId"] for r in requests]
        assert cursors[0] == 0
        assert cursors[1:] == [p.rows[-1]["rrdId"] for p in received]
    elif kind == "reports":
        assert [json.loads(r.content)["offset"] for r in requests] == [0, 2]
    else:
        cursors = [timestamp(r.url.params["dateFrom"]) for r in requests]
        assert cursors[0] < timestamp("2026-11-23T00:00:00")
        assert cursors[1:] == [
            timestamp(p.rows[-1]["lastChangeDate"]) for p in received
        ]
        assert all(r.url.params["flag"] == "0" for r in requests)


@pytest.mark.parametrize(
    "kind", ["finance", "reports", "report_details", "orders", "sales"]
)
async def test_empty_is_complete_without_pages(wb_settings, kind):
    wb_settings.mock_scenario = "empty"
    async with WBClient(wb_settings) as client:
        assert [p async for p in client.pages(query(kind, report_id=9002))] == []


async def test_daily_does_not_repeat_weekly_reports(wb_settings):
    async with WBClient(wb_settings) as client:
        assert [p async for p in client.pages(query(period="daily"))] == []


@pytest.mark.parametrize("kind", ["finance", "orders", "sales"])
async def test_repeated_page_cannot_be_reported_as_complete(
    wb_settings, install_transport, demo, kind
):
    requests = install_transport(
        lambda request, fallback: httpx.Response(200, json=demo["datasets"][kind][:2])
    )
    async with WBClient(wb_settings) as client:
        with pytest.raises(WBError, match="не продвигается"):
            _ = [p async for p in client.pages(query(kind))]
    assert len(requests) == 2


async def test_reports_repeating_despite_offset_hit_page_budget(
    wb_settings, install_transport, demo
):
    wb_settings.max_pages = 2
    requests = install_transport(
        lambda request, fallback: httpx.Response(200, json=demo["datasets"]["reports"])
    )
    async with WBClient(wb_settings) as client:
        with pytest.raises(WBError, match="WB_MAX_PAGES"):
            _ = [p async for p in client.pages(query("reports"))]
    assert len(requests) == 2


@pytest.mark.parametrize(
    "kind,response",
    [
        ("orders", httpx.Response(204)),
        ("finance", httpx.Response(200, json=[])),
        (
            "finance",
            httpx.Response(200, text="[]", headers={"Content-Type": "text/html"}),
        ),
        (
            "orders",
            httpx.Response(
                200, content=b"{", headers={"Content-Type": "application/json"}
            ),
        ),
        ("orders", httpx.Response(200, json=[{"nmId": 1}])),
    ],
)
async def test_invalid_success_response_is_rejected(
    wb_settings, install_transport, kind, response
):
    requests = install_transport(lambda request, fallback: response)
    async with WBClient(wb_settings) as client:
        with pytest.raises(WBError):
            _ = [p async for p in client.pages(query(kind))]
    assert len(requests) == 1


@pytest.mark.parametrize("scenario", ["forbidden", "rate_limit_once", "partial"])
async def test_builtin_error_scenarios(
    wb_settings, install_transport, fake_clock, scenario
):
    wb_settings.mock_scenario = scenario
    requests = install_transport()
    async with WBClient(wb_settings) as client:
        if scenario == "rate_limit_once":
            pages = [p async for p in client.pages(query())]
            assert len(pages) == 6
            assert len(requests) == 8
        else:
            with pytest.raises(WBError):
                _ = [p async for p in client.pages(query())]
            assert len(requests) == (1 if scenario == "forbidden" else 4)
    assert fake_clock.sleeps == ([1, 2] if scenario == "partial" else [])


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
async def test_retry_budget_and_delay(
    wb_settings, install_transport, fake_clock, status
):
    requests = install_transport(
        lambda request, fallback: httpx.Response(status, headers={"Retry-After": "3"})
    )
    async with WBClient(wb_settings) as client:
        with pytest.raises(WBError, match=f"HTTP {status}"):
            _ = [p async for p in client.pages(query())]
    assert len(requests) == 3
    assert fake_clock.sleeps == [3, 3]


@pytest.mark.parametrize("status", [400, 401, 402, 403, 404])
async def test_non_transient_errors_are_not_retried(
    wb_settings, install_transport, status
):
    requests = install_transport(
        lambda request, fallback: httpx.Response(status, text="PRIVATE_TOKEN_AND_BODY")
    )
    async with WBClient(wb_settings) as client:
        with pytest.raises(WBError, match=f"HTTP {status}") as caught:
            _ = [p async for p in client.pages(query())]
    assert "PRIVATE" not in str(caught.value)
    assert len(requests) == 1


async def test_long_retry_after_does_not_sleep_or_retry(
    wb_settings, install_transport, fake_clock
):
    requests = install_transport(
        lambda request, fallback: httpx.Response(429, headers={"Retry-After": "121"})
    )
    async with WBClient(wb_settings) as client:
        with pytest.raises(WBError, match="WB_MAX_WAIT_SECONDS"):
            _ = [p async for p in client.pages(query())]
    assert len(requests) == 1
    assert fake_clock.sleeps == []


@pytest.mark.parametrize("kind", ["finance", "orders"])
async def test_live_base_rate_budget_is_enforced_without_network(
    wb_settings, fake_clock, kind
):
    async with WBClient(wb_settings) as client:
        # HTTP уже заменён mock-транспортом; включаем только правила лимитов live.
        wb_settings.mode = "live"
        iterator = client.pages(query(kind))
        await anext(iterator)
        with pytest.raises(WBError, match="WB_MAX_WAIT_SECONDS"):
            await anext(iterator)
        await iterator.aclose()
    assert fake_clock.sleeps == []


@pytest.mark.parametrize("kind", ["reports", "report_details"])
async def test_base_cannot_use_restricted_finance_methods(
    wb_settings, install_transport, kind
):
    requests = install_transport()
    async with WBClient(wb_settings) as client:
        wb_settings.mode = "live"
        with pytest.raises(WBError, match="типа токена"):
            _ = [p async for p in client.pages(query(kind, report_id=9002))]
    assert requests == []


async def test_live_requires_token_before_opening_client(wb_settings):
    wb_settings.mode = "live"
    with pytest.raises(WBError, match="WB_API_TOKEN"):
        async with WBClient(wb_settings):
            pytest.fail("Live без ключа не должен открывать клиент")


async def test_missing_report_id_makes_no_http_call(wb_settings, install_transport):
    requests = install_transport()
    async with WBClient(wb_settings) as client:
        with pytest.raises(WBError, match="report_id"):
            _ = [p async for p in client.pages(query("report_details"))]
    assert requests == []


async def test_numeric_json_is_decoded_without_float(
    wb_settings, install_transport, demo
):
    row = demo["datasets"]["orders"][0]
    body = json.dumps([row]).replace(
        '"priceWithDisc": 1000', '"priceWithDisc": 0.1234567890123456789'
    )
    calls = []

    def respond(request, fallback):
        calls.append(request)
        return httpx.Response(
            200,
            content=body if len(calls) == 1 else "[]",
            headers={"Content-Type": "application/json"},
        )

    install_transport(respond)
    async with WBClient(wb_settings) as client:
        pages = [p async for p in client.pages(query("orders"))]
    assert pages[0].rows[0]["priceWithDisc"] == Decimal("0.1234567890123456789")


async def test_http_date_retry_after_is_respected(
    wb_settings, install_transport, fake_clock, monkeypatch
):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 10, 10, 0, 0, tzinfo=UTC)

    monkeypatch.setattr(client_module, "datetime", FixedDatetime)
    calls = []

    def respond(request, fallback):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(
                429, headers={"Retry-After": "Thu, 10 Dec 2026 10:00:20 GMT"}
            )
        return httpx.Response(204)

    install_transport(respond)
    async with WBClient(wb_settings) as client:
        assert [p async for p in client.pages(query())] == []
    assert fake_clock.sleeps == [20]


async def test_live_personal_interval_is_simulated(wb_settings, fake_clock):
    async with WBClient(wb_settings) as client:
        wb_settings.mode = "live"
        wb_settings.token_type = "personal"
        pages = [p async for p in client.pages(query())]
    assert len(pages) == 6
    assert fake_clock.sleeps == [60] * 6


@pytest.mark.parametrize("limit", [100001, "invalid"])
async def test_request_schema_rejects_bad_limit_before_http(
    wb_settings, install_transport, limit
):
    requests = install_transport()
    async with WBClient(wb_settings) as client:
        with pytest.raises(ValueError, match="OpenAPI"):
            await client.finance_sales_report_detailed(
                "2026-11-23", "2026-12-06", limit=limit
            )
    assert requests == []


@pytest.mark.parametrize(
    "method,url,headers",
    [
        (
            "GET",
            "https://example.org/api/v1/supplier/orders?dateFrom=2026-11-23",
            {"Authorization": "mock-only"},
        ),
        (
            "DELETE",
            "https://statistics-api.wildberries.ru/api/v1/supplier/orders?dateFrom=2026-11-23",
            {"Authorization": "mock-only"},
        ),
        (
            "GET",
            "https://statistics-api.wildberries.ru/api/v1/supplier/orders?dateFrom=2026-11-23",
            {"Authorization": "real-secret"},
        ),
    ],
)
async def test_mock_rejects_unknown_operations_and_real_tokens(method, url, headers):
    with pytest.raises(ValueError):
        WBMock()(httpx.Request(method, url, headers=headers))
