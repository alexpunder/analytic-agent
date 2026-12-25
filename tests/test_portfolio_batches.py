import asyncio
from datetime import UTC, date, datetime
from types import SimpleNamespace
from uuid import UUID

import pytest

from src.analytics.production_plan import Item, PlanningInputs, Stock
from src.integrations.marketplaces.rask_data import RaskValues
from src.reports.assortment import Product
from src.reports.portfolio import combine_resources, reconciled_week


def part(index, qty=10):
    items = [Item(id=UUID(int=i), label="Сырьё", unit="г") for i in [1, index]]
    return PlanningInputs(
        observed_at=datetime.now(UTC),
        stock_at=date(2026, 1, 5),
        scope_id="org",
        revision=str(index),
        items={i.key: i for i in items},
        recipes={},
        stock={i.key: Stock(physical=qty) for i in items},
    )


def test_common_resource_counted_once():
    merged = combine_resources([part(2), part(3)])
    assert len(merged.items) == 3
    assert sum(s.physical for s in merged.stock.values()) == 30
    with pytest.raises(ValueError, match="ресурс"):
        combine_resources([part(2), part(3, 9)])
    with pytest.raises(ValueError, match="области"):
        combine_resources([part(2), part(3).model_copy(update={"scope_id": "other"})])


def test_market_week_needs_both_totals_and_identity():
    row = Product(
        channel="wb", key="SKU", label="Товар", article="A", revenue=-80, units=-1
    )
    total = RaskValues(realized_units=-1, revenue=-80)
    assert reconciled_week([row], total).by_key == {"SKU": -1}
    assert not reconciled_week([row.model_copy(update={"article": ""})], total).by_key
    for rows in (
        [row, row],
        [],
        [row.model_copy(update={"units": 0})],
    ):
        with pytest.raises(ValueError):
            reconciled_week(rows, total)


def test_31_products_one_pool(monkeypatch):
    from src.analytics.demand_forecast import DemandForecast
    from src.reports import portfolio

    calls = []

    async def read(settings, forecast, method, profile):
        calls.append(len(forecast.series))
        return part(1 + len(calls))

    monkeypatch.setattr(portfolio, "capture_planning_inputs", read)
    forecast = DemandForecast.model_construct(
        series=tuple(SimpleNamespace(sku=str(i)) for i in range(31))
    )
    result = asyncio.run(portfolio.capture_portfolio(None, forecast, None))
    assert calls == [30, 1]
    assert len(result.stock) == 3
