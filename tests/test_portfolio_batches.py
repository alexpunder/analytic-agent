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


def test_unknown_units_exclude_whole_recipe_only():
    from uuid import UUID

    from src.integrations.onec.odata_planning import CLASSIFIER, verified_units

    item = UUID(int=1)
    unit = UUID(int=2)
    row = {
        "Номенклатура_Key": str(item),
        "Характеристика_Key": str(UUID(int=0)),
        "ЕдиницаИзмерения": str(unit),
        "ЕдиницаИзмерения_Type": "StandardODATA." + CLASSIFIER,
    }
    other = {**row, "ЕдиницаИзмерения": str(UUID(int=3))}
    accepted, invalid = verified_units(
        {"a": [row, other], "b": [row]}, {item: {"ЕдиницаИзмерения_Key": str(unit)}}, {}
    )
    assert accepted == {"b": [row]} and invalid == ["a"]


def test_limited_get_groups_do_not_lose_failures():
    import pytest

    from src.integrations.onec.odata import ODataIssue
    from src.integrations.onec.odata_planning import _Reader

    count = peak = 0

    async def read(n):
        nonlocal count, peak
        count += 1
        peak = max(count, peak)
        await asyncio.sleep(0)
        count -= 1
        if n < 0:
            raise ODataIssue("planning_transport")
        return [n]

    reader = _Reader("https://onec.example.test/", None, None)
    assert asyncio.run(reader._read_groups(range(5), read)) == list(range(5))
    assert peak == 2
    with pytest.raises(ODataIssue, match="planning_transport"):
        asyncio.run(reader._read_groups([1, -1], read))


@pytest.mark.anyio
async def test_restoring_checked_resource_parts_by_scope(tmp_path, monkeypatch):
    from src.analytics.demand_forecast import DemandForecast
    from src.reports import portfolio
    from src.reports.owners.hybrid import hybrid_archive

    given = part(2)
    counter = []

    async def read(settings, forecast, method, profile, **options):
        assert options == {"portfolio_mode": True}
        counter.append(settings)
        return given

    store = hybrid_archive(tmp_path / "db", "owner")
    monkeypatch.setattr(portfolio, "capture_planning_inputs", read)
    monkeypatch.setattr(portfolio, "odata_report_scope_key", str)
    forecast = DemandForecast.model_construct(
        target_start=given.stock_at,
        series=(SimpleNamespace(sku=next(iter(given.stock))),),
    )
    for scope, refresh in [(1, False), (1, False), (1, True), (2, False)]:
        result = await portfolio.capture_portfolio(
            scope,
            forecast,
            given,
            store=store,
            report_id="r",
            rejected={},
            refresh=refresh,
        )
        assert result == given
    assert counter == [1, 1, 2]
