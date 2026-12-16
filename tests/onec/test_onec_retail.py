"""Независимые эталоны demo-розницы: деньги, чеки, полнота и снимки."""

from datetime import date
from decimal import Decimal

import pytest

from src.analytics.onec_contracts import RetailPolicy
from src.analytics.onec_retail import calculate_retail, retail_changes
from src.integrations.onec.retail import RetailService, demo_dataset

WEEK = date(2026, 11, 30)
TODAY = date(2026, 12, 16)


@pytest.fixture
def data():
    return demo_dataset(WEEK, "test-owner", "test-database", as_of=TODAY)


def calc(data, **kwargs):
    return calculate_retail(data, WEEK, as_of=TODAY, **kwargs)


def test_independent_retail_reference(data):
    result = calc(data)
    assert result.status == "complete"
    assert {k: v.value for k, v in result.metrics.items()} == {
        "revenue": Decimal("1600.10"),
        "sale_checks": Decimal(2),
        "units": Decimal(2),
        "average_check": Decimal("800.05"),
        "items_per_check": Decimal(1),
        "cost": None,
        "profit": None,
    }
    assert result.stores["store-a"]["revenue"].value == Decimal("1100.10")
    assert set(result.products) == {"sku-0", "sku-2", "sku-3"}
    assert (
        calc(data, policy=RetailPolicy(units_basis="sales_goods"))
        .metrics["units"]
        .value
        == 3
    )


def test_idempotent_lines_and_conflicts(data):
    assert calc(
        data.model_copy(update={"lines": (*data.lines, data.lines[0])})
    ).metrics["revenue"].value == Decimal("1600.10")
    conflict = data.lines[0].model_copy(update={"quantity": Decimal(7)})
    assert (
        calc(data.model_copy(update={"lines": (*data.lines, conflict)}))
        .metrics["revenue"]
        .value
        is None
    )
    conflict = data.lines[1].model_copy(update={"store_id": "other"})
    assert (
        "conflicting_document"
        in calc(data.model_copy(update={"lines": (data.lines[0], conflict)})).warnings
    )


@pytest.mark.parametrize(
    "patch",
    [{"operation": "unknown"}, {"category": "unknown"}, {"deletion_mark": True}],
)
def test_unknown_rows_not_zero(data, patch):
    row = data.lines[0].model_copy(update=patch)
    result = calc(data.model_copy(update={"lines": (row,)}))
    assert result.status == "partial" and result.metrics["revenue"].value is None


def test_empty_returns_and_deleted_rule(data):
    empty = calc(data.model_copy(update={"lines": ()}))
    assert (
        empty.metrics["revenue"].value == 0
        and empty.metrics["average_check"].value is None
    )
    ret = calc(data.model_copy(update={"lines": (data.lines[3],)}))
    assert (
        ret.metrics["revenue"].value == -100 and ret.metrics["sale_checks"].value == 0
    )
    row = data.lines[0].model_copy(update={"deletion_mark": True})
    assert calc(
        data.model_copy(update={"lines": (row,)}),
        policy=RetailPolicy(include_deleted=True),
    ).metrics["revenue"].value == Decimal("1000.10")
    assert (
        calc(
            data.model_copy(update={"lines": (row,)}),
            policy=RetailPolicy(include_deleted=False),
        )
        .metrics["revenue"]
        .value
        == 0
    )
    assert (
        calc(
            data.model_copy(
                update={"lines": (row.model_copy(update={"posted": False}),)}
            )
        ).status
        == "complete"
    )


def test_timezone_boundary_and_half_up(data):
    row = data.lines[0].model_copy(update={"amount_after_discount": Decimal("0.005")})
    assert calc(data.model_copy(update={"lines": (row,)})).metrics[
        "revenue"
    ].value == Decimal("0.01")
    from datetime import datetime

    outside = row.model_copy(
        update={"occurred_at": datetime.fromisoformat("2026-12-06T22:00:00+00:00")}
    )
    assert (
        calc(data.model_copy(update={"lines": (outside,)})).metrics["revenue"].value
        == 0
    )


def test_incomplete_and_exact_changes(data):
    assert (
        calc(data.model_copy(update={"status": "partial"})).metrics["sale_checks"].value
        is None
    )
    empty = calc(data.model_copy(update={"lines": ()}))
    changes = retail_changes(calc(data).metrics, empty.metrics)
    assert (
        changes["revenue"]["percent"] is None
        and changes["revenue"]["reason"] == "zero_base"
    )
    a = data.lines[0].model_copy(update={"amount_after_discount": Decimal("0.014")})
    b = a.model_copy(update={"amount_after_discount": Decimal("0.006")})
    changes = retail_changes(
        calc(data.model_copy(update={"lines": (a,)})).metrics,
        calc(data.model_copy(update={"lines": (b,)})).metrics,
    )
    assert changes["revenue"]["percent"] == Decimal("133.33")


@pytest.mark.anyio
async def test_saved_scope_reopen_and_yoy(settings):
    service = RetailService(settings, "test-owner")
    result = await service.collect(WEEK, include_yoy=True)
    saved = await service.get(result.calculation_id)
    assert saved.model_dump_json() == result.model_dump_json()
    assert result.comparable_store_ids == ("store-a", "store-b")
    assert result.yoy["revenue"]["percent"] == 0
    assert await RetailService(settings, "other").get(result.calculation_id) is None
    source = await service.get_source(result.current.source_id)
    await service.save_source(source)
    with pytest.raises(ValueError):
        await service.save_source(source.model_copy(update={"lines": ()}))
    with pytest.raises(ValueError):
        await service.from_saved(WEEK, result.previous.source_id)
    settings.mode = "live"
    with pytest.raises(ValueError):
        await RetailService(settings, "test-owner").collect(WEEK)


@pytest.mark.anyio
async def test_unavailable_demo_history(settings):
    result = await RetailService(settings, "test-owner").collect(date(2026, 12, 7))
    assert result.current.status == "unavailable"
    assert result.current.metrics["revenue"].value is None
