"""Стресс и обратный поиск первого нарушения без предположения о монотонности."""

from decimal import Decimal as D

from src.analytics.linked import DecisionPolicy, ScenarioDefinition, simulate
from src.reports.owners.base import Contract, Date, Exact


class StressPoint(Contract):
    factor: str
    change: Exact
    shortage: Exact
    first: Date | None
    margin: Exact | None


def stress(snapshot, scenario, policy, field, grid, *, minimum_margin=None):
    """Перебрать явно заданную сетку, остановиться при первом дефиците или нарушении порога."""
    if field not in {
        "demand_pct",
        "delivery_delay",
        "cost_pct",
        "price_pct",
        "capacity_pct",
    }:
        raise ValueError("Недопустимый фактор")
    points = []
    for number in grid:
        s = ScenarioDefinition.model_validate({**scenario.model_dump(), field: number})
        result = simulate(snapshot, s, policy)
        margin = result.total("margin")
        first = next((w.day for w in result.weeks if w.shortage), None)
        if minimum_margin is not None and margin is None:
            raise ValueError("Не хватает стоимости для проверки порога")
        points.append(
            StressPoint(
                factor=field,
                change=number,
                shortage=result.total("shortage", whole=True),
                first=first,
                margin=margin,
            )
        )
        if first or (minimum_margin is not None and margin < minimum_margin):
            break
    return tuple(points)


def sensitivity(snapshot, scenario):
    """Отключать по одному событию и возвращать вклад в разрыв при остальных равных."""
    policy = DecisionPolicy(allocation="adapt")
    base = simulate(snapshot, scenario, policy)
    summary = {}
    for field in (
        "demand_pct",
        "delivery_delay",
        "cost_pct",
        "price_pct",
        "capacity_pct",
        "purchase_pct",
        "shipping_delay",
        "shifts",
    ):
        if getattr(scenario, field):
            change = scenario.model_copy(
                update={
                    field: ()
                    if field == "shifts"
                    else D(0)
                    if field.endswith("_pct")
                    else 0
                }
            )
            other = simulate(snapshot, change, policy)
            left, right = base.total("margin"), other.total("margin")
            summary[field] = (
                base.total("shortage") - other.total("shortage"),
                left - right if None not in (left, right) else None,
            )
    return dict(
        sorted(summary.items(), key=lambda x: (-abs(x[1][0]), -abs(x[1][1] or 0)))
    )
