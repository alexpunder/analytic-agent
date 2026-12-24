"""Контрольный расчёт по родителям в графе норм. Не использует итоговые количества как вход."""

from collections import defaultdict
from datetime import timedelta
from decimal import ROUND_CEILING, ROUND_HALF_UP, localcontext
from decimal import Decimal as D
from graphlib import TopologicalSorter

from src.analytics.demand_forecast import DemandForecast
from src.analytics.production_plan import PlanningInputs, ProductionPlan
from src.validation.archive import compare
from src.validation.coverage import WEEK


def order_inputs(forecast, inputs, plan):
    if (
        forecast.forecast_id,
        inputs.revision,
        forecast.target_start,
        inputs.scope_id,
    ) != (plan.forecast_id, plan.source_revision, plan.stock_at, plan.scope_id):
        raise ValueError("Разные версии плана и исходных данных")
    selected = [
        s for s in forecast.series if s.method == plan.method and s.sku in inputs.items
    ]
    if len({s.sku for s in selected}) != len(selected) or not selected:
        raise ValueError("Неоднозначный состав прогноза")
    if (
        inputs.stock_at != forecast.target_start
        or len(selected) != len(plan.forecast_skus)
        or {s.sku for s in selected} != set(plan.forecast_skus)
    ):
        raise ValueError("Разные дата остатков или товары прогноза и плана")
    weeks = {forecast.target_start + i * WEEK for i in range(forecast.horizon_weeks)}
    if any(
        len(s.points) != len(weeks) or {p.week_start for p in s.points} != weeks
        for s in selected
    ):
        raise ValueError("Пропущены или повторяются недели прогноза")
    graph = TopologicalSorter()
    todo = [s.sku for s in selected]
    visited = set()
    parents = defaultdict(list)
    while todo:
        key = todo.pop()
        if key in visited:
            continue
        visited.add(key)
        graph.add(key)
        if key in inputs.recipes:
            for c in inputs.recipes[key].components:
                graph.add(c.key, key)
                parents[c.key].append((key, c.per_unit))
                todo.append(c.key)
    return (
        list(graph.static_order()),
        parents,
        {s.sku: {p.week_start: p.predicted_units for p in s.points} for s in selected},
    )


def lot_size(gap, lot, piece):
    if gap <= 0:
        return D(0)
    minimum = lot.minimum if lot else D(0)
    step = lot.multiple if lot else None
    target = max(minimum, gap)
    if not step and not piece:
        return target
    step = step or D(1)
    return step * (target / step).to_integral_value(rounding=ROUND_CEILING)


def verify(forecast, inputs, plan):
    order, parents, roots = order_inputs(forecast, inputs, plan)
    by_row = {(r.key, r.week): r for r in plan.rows}
    adjustments = {(a.key, a.week): a.demand_delta for a in plan.adjustments}
    result = [
        compare("unique_rows", len(plan.rows), len(by_row)),
        compare("grid", len(order) * forecast.horizon_weeks, len(plan.rows)),
    ]
    with localcontext() as ctx:
        ctx.prec = 48
        amounts = {}
        for sku in order:
            stock = inputs.stock.get(sku)
            if not stock or stock.physical is None:
                result.append(compare(sku + "/opening", None, None))
                continue
            opening = firm = stock.physical - stock.protected
            local = None
            if inputs.target and stock.location_coverage:
                local = sum(
                    (
                        s.physical - s.protected
                        for s in stock.locations
                        if s.key == inputs.target.key
                    ),
                    D(0),
                )
            lot = inputs.lots.get(sku)
            for i in range(forecast.horizon_weeks):
                day = inputs.stock_at + i * WEEK
                key = sku, day
                row = by_row.get(key)
                base = roots[sku].get(day) if sku in roots else D(0)
                stem = sku + "/" + str(day) + "/"
                if (
                    not row
                    or base is None
                    or any((parent, day) not in amounts for parent, _ in parents[sku])
                ):
                    result.append(compare(stem + "coverage", None, None))
                    break
                need = max(D(0), base + adjustments.get(key, 0)) + sum(
                    (amounts[parent, day] * rate).quantize(
                        D("1e-8"), rounding=ROUND_HALF_UP
                    )
                    for parent, rate in parents[sku]
                )
                incoming = [r for r in stock.receipts if day <= r.due < day + WEEK]
                arrivals = sum((r.quantity for r in incoming), D(0))
                gap = max(D(0), need - opening - arrivals)
                qty = amounts[key] = lot_size(gap, lot, inputs.items[sku].piece)
                final = opening + arrivals + qty - need
                for field, amount in [
                    ("demand", need),
                    ("opening", opening),
                    ("receipts", arrivals),
                    ("shortage", gap),
                    ("quantity", qty),
                    ("expected_end", final),
                ]:
                    result.append(compare(stem + field, amount, getattr(row, field)))
                make = (
                    sku in roots
                    or sku in inputs.recipes
                    or sku in inputs.manufactured_skus
                )
                result.append(
                    compare(
                        stem + "role", "manufacture" if make else "purchase", row.role
                    )
                )
                if qty and not make and lot and lot.lead_days is not None:
                    result.append(
                        compare(
                            stem + "order_by",
                            day - timedelta(days=lot.lead_days),
                            row.order_by,
                        )
                    )
                if row.timing:
                    result.append(
                        compare(
                            stem + "early_gap",
                            max(D(0), need - firm),
                            row.timing.early_gap,
                        )
                    )
                    result.append(
                        compare(
                            stem + "later",
                            sum(r.quantity for r in incoming if r.due > day),
                            row.timing.arrivals_later,
                        )
                    )
                    if local is not None and parents[sku]:
                        result.append(
                            compare(
                                stem + "target_gap",
                                max(D(0), need - local),
                                row.timing.target_gap,
                            )
                        )
                if local is not None:
                    local += (
                        sum(
                            r.quantity
                            for r in incoming
                            if r.location and r.location.key == inputs.target.key
                        )
                        - need
                    )
                firm += arrivals - need
                opening = final
    return result


def archived(records):
    result = []
    for record in records:
        plan = ProductionPlan.model_validate(record["body"])
        checked = verify(
            DemandForecast.model_validate(record["forecast"]),
            PlanningInputs.model_validate(record["inputs"]),
            plan,
        )
        result.append(
            {
                "plan": plan.id,
                "rows": len(plan.rows),
                "checked": len(checked),
                "exceptions": [r for r in checked if r["status"] != "match"],
            }
        )
    return result
