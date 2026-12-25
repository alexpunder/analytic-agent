"""Нагрузочный пример с общими материалами и цехами. Все данные синтетические."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from time import perf_counter
from uuid import UUID

import pytest

from src.analytics.business_state import BusinessSnapshot, SalesLine
from src.analytics.capacity import ResourceCapacity
from src.analytics.linked import DecisionPolicy, ScenarioDefinition, simulate
from src.analytics.production_plan import Component, Item, PlanningInputs, Recipe, Stock
from src.analytics.season import ForecastWindow
from src.analytics.simulation import fingerprint

ORIGIN = date(2026, 6, 1)


def portfolio(count, season=False):
    window = ForecastWindow.season(ORIGIN)
    horizon = window.horizon + window.lead if season else 4
    material = Item(id=UUID(int=1), unit="шт", piece=True, label="Флаконы")
    products = [
        Item(id=UUID(int=i + 100), label=f"Товар {i}", piece=True, unit="шт")
        for i in range(count)
    ]
    items = {r.key: r for r in [material, *products]}
    resources = {
        k: Stock(physical=count * horizon * 10 if k == material.key else 0)
        for k in items
    }
    recipes = {
        r.key: Recipe(
            version_id="v", components=(Component(key=material.key, per_unit=1),)
        )
        for r in products
    }
    plan = PlanningInputs(
        observed_at=datetime(2026, 6, 1, tzinfo=UTC),
        stock_at=ORIGIN,
        scope_id="synthetic",
        revision="v",
        items=items,
        stock=resources,
        recipes=recipes,
    )
    capacity = tuple(
        ResourceCapacity(
            site=f"site{j}",
            hours=(count // 2 or 1,) * horizon,
            source="schedule",
            rates={r.key: Decimal(".10") for r in products[j::2]},
            evidence=("hours",),
        )
        for j in range(2)
    )
    rows = tuple(
        SalesLine(
            sku=r.key, channel=c, units=(q,) * horizon, price=400 + i % 10, cost=100
        )
        for i, r in enumerate(products)
        for c, q in (("wb", 6), ("retail", 4))
    )
    return BusinessSnapshot(
        id="b",
        report_id="r",
        catalog_id="c",
        forecast_ids=tuple(str(n) for n in range(len(rows))),
        synthetic=True,
        inputs=plan,
        lines=rows,
        capacity=capacity,
        target_offset=window.lead if season else 0,
    )


@pytest.mark.parametrize("season", [False, True])
def test_shared_pool_and_competing_groups(season):
    s = portfolio(32, season)
    scenario = ScenarioDefinition(
        channel="wb", demand_pct=50, capacity_pct=-20, delivery_delay=7
    )
    result = simulate(s, scenario, DecisionPolicy(allocation="adapt"))
    assert result.weeks[-1].day == ORIGIN + timedelta(weeks=s.horizon - 1)
    assert result.target_offset == (17 if season else 0)
    assert result.total("fulfilled", whole=True) == 32 * 8 * s.horizon
    assert result.total("shortage") == 32 * 5 * (s.horizon - s.target_offset)
    for week in result.weeks:
        assert week.used_hours == {"site0": Decimal("12.8"), "site1": Decimal("12.8")}
        assert sum(v[0] for v in week.channels.values()) == week.fulfilled
        assert week.end_stock == 0
        assert week.demand == week.shortage + week.fulfilled


def measure(count, season):
    """Проверить время от чтения подготовленных входов до двух вариантов без сети."""
    from src.analytics.optimization import optimize
    from src.analytics.policies import OptimizationRequest

    data = portfolio(count, season)
    raw = data.model_dump_json()
    start = perf_counter()
    s = BusinessSnapshot.model_validate_json(raw)
    assert fingerprint(s) == fingerprint(data)
    change = ScenarioDefinition(demand_pct=25, capacity_pct=-10, channel="wb")
    for args in (ScenarioDefinition(), change):
        result = simulate(s, args, DecisionPolicy())
        assert len(result.weeks) == s.horizon
    elapsed = perf_counter() - start
    print(count, s.horizon, len(raw.encode()), round(elapsed, 3), flush=True)
    job = optimize(s, OptimizationRequest(scenario=change))
    print(
        "Поиск",
        len(job.attempts),
        len(job.selected),
        round(perf_counter() - start - elapsed, 3),
        flush=True,
    )
    assert not job.timed_out


if __name__ == "__main__":
    for seasonal in (False, True):
        measure(1000, seasonal)
