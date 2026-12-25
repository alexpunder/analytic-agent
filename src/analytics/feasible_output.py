"""Исполнимые партии на определённую дату по единому пулу доступных ресурсов."""

from collections import defaultdict
from datetime import timedelta
from decimal import Decimal as D
from typing import NamedTuple

from src.analytics.business_state import POOL, BusinessState, Movement
from src.analytics.production_plan import Lot, PlanningInputs, _lot_quantity, _order


class Output(NamedTuple):
    requested: D
    produced: D
    consumed: dict[str, D]
    shortages: dict[str, D]
    ready_in_days: int


def produce(
    state: BusinessState,
    inputs: PlanningInputs,
    sku: str,
    needed: D,
    *,
    available=None,
    rates=None,
):
    """Проверить целые партии до списаний. Нужда в сырье не создаёт виртуальной поставки.

    Вложенные изделия с ненулевым сроком должны быть на складе к запуску.
    При неопределённом сроке расчёт является условным с выпуском в день запуска.
    """
    if needed < 0 or sku not in inputs.recipes:
        raise ValueError("Для выпуска нужны состав и неотрицательная потребность")
    available = {} if available is None else available
    rates = {} if rates is None else rates
    order = _order([sku], inputs.recipes)
    lot = inputs.lots.get(sku, Lot())
    target = _lot_quantity(needed, lot, True)
    step = lot.multiple or D(1)
    if step != int(step):
        raise ValueError("Выпуск в штуках требует целой кратности")

    def trial(quantity):
        required = defaultdict(D)
        required[sku] = quantity
        issues = {}
        consumed = {}
        extra = {}
        hours = defaultdict(D)
        for key in order:
            need = required[key]
            if key != sku:
                consumed[key] = min(need, state.free[key, POOL])
                need -= consumed[key]
            if not need:
                continue
            rule = inputs.lots.get(key, Lot())
            if key not in inputs.recipes or (key != sku and rule.lead_days != 0):
                issues[key] = need
                continue
            batch = _lot_quantity(need, rule, inputs.items[key].piece)
            if batch > need:
                extra[key] = batch - need
            for site, rate in rates.get(key, {}).items():
                hours[site] += batch * rate
            for c in inputs.recipes[key].components:
                required[c.key] += batch * c.per_unit
        for site, q in hours.items():
            if q > available.get(site, D(0)):
                issues["hours/" + site] = q - available.get(site, D(0))
        return issues, consumed, extra, hours

    shortages, used, surplus, spent = trial(target)
    amount = target
    if shortages:
        low, high = 0, int(target / step)
        while high - low > 1:
            mid = (low + high) // 2
            if trial(mid * step)[0]:
                high = mid
            else:
                low = mid
        amount = _lot_quantity(low * step, lot, True)
        _, used, surplus, spent = trial(amount)
    for k, q in used.items():
        state.take((k, POOL), q)
    for k, q in spent.items():
        available[k] -= q
    lead = lot.lead_days or 0
    if amount:
        for key, quantity in [*surplus.items(), (sku, amount)]:
            state.schedule(
                Movement(
                    id=f"output-{len(state.ids)}",
                    sku=key,
                    kind="production",
                    due=state.day + timedelta(days=lead if key == sku else 0),
                    quantity=quantity,
                )
            )
        state.advance(state.day)
    return Output(target, amount, used, shortages, lead)
