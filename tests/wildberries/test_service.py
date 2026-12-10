"""Полнота загрузки, сохранение запусков и точные агрегаты исходных полей."""

import asyncio
import json
import sqlite3
from copy import deepcopy
from datetime import date
from decimal import Decimal

import httpx
import pytest
from pydantic import ValidationError

from src.analytics.wb import WBAggregator
from src.integrations.wildberries import service as service_module
from src.integrations.wildberries.client import WBError
from src.integrations.wildberries.models import WBRequest
from src.integrations.wildberries.service import WBService
from src.integrations.wildberries.store import WBStore

pytestmark = pytest.mark.anyio


def week(kind="orders"):
    return WBRequest(kind=kind, start=date(2026, 11, 23), end=date(2026, 11, 29))


async def test_completed_run_is_saved_and_read_without_requests(
    wb_service, install_transport
):
    requests = install_transport()
    result = await wb_service.load(week())
    assert result.status == "complete"
    assert result.mode == "mock"
    assert result.rows == 7  # Страницы отобраны по изменениям, бизнес-фильтр отдельно.
    assert result.aggregates["selected_rows"] == 4
    assert result.aggregates["order_counts"] == {
        "orders_total_including_cancelled": 4,
        "cancelled_orders": 1,
        "orders_without_cancellation": 3,
        "unit": "Одна строка WB — одна заказанная единица товара, не покупательская корзина",
    }
    count = len(requests)
    saved = await WBStore(wb_service.store.path, "test-owner", "test-account").get(
        result.run_id
    )
    assert saved["result"] == result.model_dump(mode="json")
    assert saved["parameters"]["timezone"] == "Europe/Moscow"
    assert saved["parameters"]["boundaries"] == "обе даты включительно"
    assert saved["status"] == "complete"
    assert len(requests) == count
    with sqlite3.connect(wb_service.store.path) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        pages = connection.execute(
            "SELECT body FROM wb_pages WHERE run_id=? ORDER BY page", (result.run_id,)
        ).fetchall()
    assert len(pages) == result.pages == 4
    assert sum(len(json.loads(p[0])) for p in pages) == 7


@pytest.mark.parametrize(
    "owner,account", [("other", "test-account"), ("test-owner", "other")]
)
async def test_runs_are_isolated_by_owner_and_account(wb_service, owner, account):
    result = await wb_service.load(week())
    other = WBStore(wb_service.store.path, owner, account)
    assert await other.get(result.run_id) is None
    await other.finish(result.run_id, "unavailable", "null")
    assert (await wb_service.store.get(result.run_id))["status"] == "complete"


async def test_refresh_creates_new_snapshot_without_multiplying_totals(wb_service):
    first = await wb_service.load(week())
    second = await wb_service.load(week())
    assert first.run_id != second.run_id
    assert first.aggregates == second.aggregates
    assert (await wb_service.store.get(first.run_id))["result"] == first.model_dump(
        mode="json"
    )


@pytest.mark.parametrize(
    "scenario,status,rows",
    [
        ("empty", "complete", 0),
        ("forbidden", "unavailable", 0),
        ("partial", "partial", 2),
    ],
)
async def test_empty_failed_and_partial_runs_are_distinct(
    wb_service, fake_clock, scenario, status, rows
):
    wb_service.settings.mock_scenario = scenario
    result = await wb_service.load(week("finance"))
    assert result.status == status
    assert result.rows == rows
    assert (await wb_service.store.get(result.run_id))["status"] == status
    if status != "complete":
        assert result.warnings


async def test_max_pages_keeps_partial_data(wb_service):
    wb_service.settings.max_pages = 1
    result = await wb_service.load(week("finance"))
    assert result.status == "partial"
    assert result.pages == 1
    assert result.rows == 2
    assert any("WB_MAX_PAGES" in w for w in result.warnings)


async def test_row_budget_is_not_full_success(wb_service, monkeypatch):
    monkeypatch.setattr(service_module, "MAX_ROWS", 3)
    result = await wb_service.load(week("finance"))
    assert result.status == "partial"
    assert result.rows == 2
    assert result.aggregates["selected_rows"] == 2


async def test_invalid_contract_is_saved_as_unavailable(wb_service, install_transport):
    install_transport(lambda request, fallback: httpx.Response(200, json=[{"nmId": 1}]))
    result = await wb_service.load(week())
    assert result.status == "unavailable"
    assert result.rows == result.pages == 0
    assert (await wb_service.store.get(result.run_id))["status"] == "unavailable"


@pytest.mark.parametrize("days,status", [(30, "complete"), (31, "unavailable")])
async def test_31_calendar_day_limit(wb_service, days, status):
    from datetime import timedelta

    request = week()
    request.end = request.start + timedelta(days=days)
    result = await wb_service.load(request)
    assert result.status == status


async def test_reversed_dates_rejected_before_service():
    with pytest.raises(ValidationError):
        WBRequest(kind="orders", start="2026-12-06", end="2026-11-23")


async def test_interrupted_run_is_recognizable_after_reopen(wb_service):
    await wb_service.store.start("interrupted", "mock", {"kind": "orders"})
    restored = await WBStore(wb_service.store.path, "test-owner", "test-account").get(
        "interrupted"
    )
    assert restored["status"] == "running"
    assert restored["result"] is None


async def test_parallel_load_rejected_and_cancel_releases_lock(wb_service, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    original_page = wb_service.store.page

    async def pause(*args):
        await original_page(*args)
        entered.set()
        await release.wait()

    monkeypatch.setattr(wb_service.store, "page", pause)
    task = asyncio.create_task(wb_service.load(week()))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        with pytest.raises(WBError, match="Уже выполняется"):
            await wb_service.load(week())
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
    monkeypatch.setattr(wb_service.store, "page", original_page)
    assert (await wb_service.load(week())).status == "complete"


async def test_decimal_and_inclusive_business_dates(demo):
    rows = deepcopy(demo["datasets"]["orders"][:2])
    rows[0].update(date="2026-11-23T00:00:00", priceWithDisc=Decimal("0.10"))
    rows[1].update(date="2026-11-29T23:59:59", priceWithDisc=Decimal("0.20"))
    aggregator = WBAggregator(week())
    aggregator.add(rows)
    outside = deepcopy(rows[0])
    outside.update(srid="outside", date="2026-11-30T00:00:00")
    aggregator.add([outside])
    result = aggregator.result()
    assert result["selected_rows"] == 2
    assert result["groups"]["ordered"]["sums"]["priceWithDisc"] == "0.30"


async def test_duplicates_and_changed_state_are_not_double_counted(demo):
    row = deepcopy(demo["datasets"]["orders"][0])
    aggregator = WBAggregator(week())
    aggregator.add([row, row])
    assert aggregator.result()["selected_rows"] == 1
    assert aggregator.result()["duplicate_rows_skipped"] == 1
    changed = row | {"lastChangeDate": "2026-12-01T10:00:00"}
    with pytest.raises(ValueError, match="изменилось"):
        aggregator.add([changed])


async def test_finance_keeps_unknown_and_non_sku_operations_separate(demo):
    row = deepcopy(demo["datasets"]["finance"][0])
    row.update(nmId=0, sellerOperName="Новая неизвестная операция", retailAmount="0.10")
    aggregator = WBAggregator(week("finance"))
    aggregator.add([row, row])
    result = aggregator.result()
    assert result["selected_rows"] == 1
    assert result["duplicate_rows_skipped"] == 1
    assert len(result["groups"]) == 1
    group = next(iter(result["groups"].values()))
    assert group["sums"]["retailAmount"] == "0.10"


async def test_return_of_previous_week_is_separate_event(demo):
    request = WBRequest(kind="sales", start="2026-11-30", end="2026-12-06")
    aggregator = WBAggregator(request)
    aggregator.add(demo["datasets"]["sales"])
    result = aggregator.result()
    assert result["selected_rows"] == 3
    assert result["groups"]["sale"]["rows"] == 2
    assert result["groups"]["return"]["rows"] == 1


async def test_additional_api_field_is_allowed_but_missing_required_is_not(demo):
    from src.integrations.wildberries.contracts import validate_response

    row = deepcopy(demo["datasets"]["finance"][0])
    row["futureField"] = "new"
    validate_response("finance", [row])
    del row["rrdId"]
    with pytest.raises(ValueError, match="OpenAPI"):
        validate_response("finance", [row])
