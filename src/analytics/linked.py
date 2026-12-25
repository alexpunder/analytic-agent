"""Единая недельная модель альтернатив. Факты, гипотезы и действия хранятся отдельно."""

from collections import defaultdict
from datetime import timedelta
from decimal import ROUND_HALF_UP
from decimal import Decimal as D
from typing import Literal

from pydantic import Field, model_validator

from src.analytics.business_state import (
    POOL,
    Amount,
    BusinessSnapshot,
    BusinessState,
    Movement,
)
from src.analytics.capacity import budgets
from src.analytics.feasible_output import produce
from src.reports.owners.base import ID, Contract, Date, Exact
from src.reports.owners.calculations import rounded

ZERO = D(0)
DAY = timedelta(days=1)


class Shift(Contract):
    source: tuple[ID, ID]
    destination: tuple[ID, ID]
    units: int = Field(gt=0)


class ScenarioDefinition(Contract):
    channel: ID | None = None
    sku: ID | None = None
    demand_pct: Exact = Field(default=D(0), ge=-100, le=500)
    price_pct: Exact = Field(default=D(0), ge=-100, le=500)
    cost_pct: Exact = Field(default=D(0), ge=-100, le=500)
    capacity_pct: Exact = Field(default=D(0), ge=-100, le=500)
    delivery_delay: int = Field(default=0, ge=0, le=365)
    shipping_delay: int = Field(default=0, ge=0, le=365)
    purchase_pct: Exact = Field(default=D(0), ge=-100, le=500)
    shifts: tuple[Shift, ...] = ()
    from_week: int = Field(default=0, ge=0, le=51)

    def matches(self, line):
        return (not self.channel or line.channel == self.channel) and (
            not self.sku or line.sku == self.sku
        )


class DecisionPolicy(Contract):
    allocation: Literal["baseline", "adapt", "margin", "proportional"] = "baseline"
    output_pct: int = Field(default=0, ge=-100, le=200)
    reserve_weeks: int = Field(default=0, ge=0, le=4)
    advance_days: int = Field(default=0, ge=0, le=365)
    action_cost: Amount = ZERO
    priority: tuple[ID, ...] = ()
    extra_orders: tuple[Movement, ...] = ()
    purchase_spend: Amount | None = None

    @model_validator(mode="after")
    def valid(self):
        if any(o.kind != "purchase" or o.site != POOL for o in self.extra_orders):
            raise ValueError("Можно предложить только закупку на общий склад")
        if self.extra_orders and self.purchase_spend is None:
            raise ValueError("Для новой закупки нужно обоснование стоимости")
        if not self.extra_orders and self.purchase_spend:
            raise ValueError("Нет закупки для указанного расхода")
        return self


class WeekResult(Contract):
    day: Date
    demand: Amount
    fulfilled: Amount
    shortage: Amount
    end_stock: Amount
    transferred: Amount = ZERO
    covered_margin: Exact | None = None
    covered_sales: Amount = ZERO
    production: Amount
    revenue: Exact | None
    margin: Exact | None
    net: Exact | None
    gaps: dict[str, Exact]
    used_hours: dict[str, Exact]
    channels: dict[str, tuple[Exact, Exact, Exact | None]]


class SimulationResult(Contract):
    snapshot: ID
    policy: DecisionPolicy
    weeks: tuple[WeekResult, ...]
    opening_deficit: dict[ID, Exact]
    target_offset: int
    assumptions: tuple[str, ...]

    def total(self, name, *, whole=False):
        values = [
            getattr(w, name) for w in self.weeks[0 if whole else self.target_offset :]
        ]
        return None if None in values else sum(values, ZERO)

    @property
    def shortage_rate(self):
        demand = self.total("demand")
        return self.total("shortage") / demand if demand else None

    @property
    def average_inventory(self):
        return self.total("end_stock", whole=True) / len(self.weeks)


def adjusted(units, pct):
    return (units * (100 + D(pct)) / 100).quantize(D(1), rounding=ROUND_HALF_UP)


def demand(snapshot, scenario, week):
    """Перенос сохраняет сумму после внешнего изменения спроса."""
    active = week >= scenario.from_week
    result = {
        r.key: adjusted(
            r.units[week], scenario.demand_pct if active and scenario.matches(r) else 0
        )
        for r in snapshot.lines
    }
    if active:
        for shift in scenario.shifts:
            if (
                shift.source == shift.destination
                or shift.destination not in result
                or result.get(shift.source, ZERO) < shift.units
            ):
                raise ValueError("Перенос превышает спрос или нет пары в данном срезе")
            result[shift.source] -= shift.units
            result[shift.destination] += shift.units
    return result


def pricing(row, scenario, week):
    apply = week >= scenario.from_week and scenario.matches(row)
    p = (
        row.price * (100 + scenario.price_pct) / 100
        if row.price is not None and apply
        else row.price
    )
    c = (
        row.cost * (100 + scenario.cost_pct) / 100
        if row.cost is not None and apply
        else row.cost
    )
    return p, c


def money_add(total, amount):
    return None if total is None or amount is None else total + amount


def initial(snapshot, scenario, policy):
    state = BusinessState(snapshot)
    first = state.day + timedelta(weeks=scenario.from_week)
    pending = state.pending
    state.pending = defaultdict(list)
    for day, events in pending.items():
        for event in events:
            if day >= first and event.kind == "purchase":
                day_of_receipt = max(
                    state.day,
                    day + (scenario.delivery_delay - policy.advance_days) * DAY,
                )
                event = event.model_copy(
                    update={
                        "due": day_of_receipt,
                        "quantity": event.quantity
                        * (100 + scenario.purchase_pct)
                        / 100,
                    }
                )
            state.pending[event.due].append(event)
    for event in policy.extra_orders:
        lot = snapshot.inputs.lots.get(event.sku)
        if (
            not lot
            or lot.lead_days is None
            or (event.due - state.day).days < lot.lead_days
            or event.quantity < lot.minimum
            or lot.multiple
            and event.quantity % lot.multiple
        ):
            raise ValueError("Нарушена партия или срок закупки")
        state.schedule(event)
    return state


def simulate(
    snapshot: BusinessSnapshot,
    scenario: ScenarioDefinition,
    policy: DecisionPolicy,
    *,
    errors=None,
):
    """Сравнить действия на фиксированном прогнозе. Реализация ошибки доступна только после распределения."""
    if scenario.from_week >= snapshot.horizon or not any(
        scenario.matches(x) for x in snapshot.lines
    ):
        raise ValueError("Событие вне охвата модели")
    if errors is not None and len(errors) != snapshot.horizon:
        raise ValueError("Не совпадают горизонты ошибок и плана")
    state = initial(snapshot, scenario, policy)
    opening = {key: v for (key, _), v in state.debt.items() if v}
    notes = list(snapshot.assumptions)
    notes.append(
        "Недельное исполнение проверено на начало понедельника. Поступление позже переносится к следующей проверке."
    )
    if scenario.price_pct and not scenario.demand_pct:
        notes.append("Реакция покупателей на цену не задана. Объём спроса сохранён.")
    if any(c.source == "historical" for c in snapshot.capacity):
        notes.append("Мощность оценена по выпуску и часам участка.")
    if policy.advance_days:
        notes.append("Ускорение требует подтверждения поставщика и цены.")
    groups = defaultdict(list)
    for r in snapshot.lines:
        groups[r.sku].append(r)
    if set(policy.priority) - groups.keys():
        raise ValueError("Приоритет содержит неизвестный товар")
    forecasts = [demand(snapshot, scenario, n) for n in range(snapshot.horizon)]
    plans = (
        forecasts
        if policy.allocation != "baseline"
        else [
            {r.key: adjusted(r.units[j], 0) for r in snapshot.lines}
            for j in range(snapshot.horizon)
        ]
    )
    weeks = []
    for i, expected in enumerate(forecasts):
        day = snapshot.inputs.stock_at + timedelta(weeks=i)
        state.advance(day)
        available, rates = budgets(
            snapshot, i, scenario.capacity_pct if i >= scenario.from_week else 0
        )
        initial_hours = available.copy()
        gaps = defaultdict(D)
        produced = transferred = ZERO

        def value(line, i=i):
            p, c = pricing(line, scenario, i)
            return p - c if p is not None and c is not None else D("-Infinity")

        def order(sku):
            rank = (
                policy.priority.index(sku)
                if sku in policy.priority
                else len(policy.priority)
            )
            return (
                rank,
                -max(map(value, groups[sku]))
                if policy.allocation == "margin"
                else ZERO,
                sku,
            )

        arriving = defaultdict(list)
        for due, movements in state.pending.items():
            index = i + ((due - day).days + 6) // 7
            for movement in movements:
                arriving[movement.sku, index].append(movement)
        for sku in sorted(groups, key=order):
            lines = groups[sku]
            planned = {r.key: plans[i][r.key] for r in lines}
            lot = snapshot.inputs.lots.get(sku)
            delay = (lot.lead_days or 0) if lot else 0
            ready = i + (delay + 6) // 7
            desired = ZERO
            if ready < snapshot.horizon and sku in snapshot.inputs.recipes:
                # На дату готовности партии учитываем уже запущенные партии,
                # подтверждённые приходы и товар в пути только с даты приёмки.
                pool = state.free[sku, POOL] - state.debt[sku, POOL]
                stock = {r.key: state.free[r.key] for r in lines}
                for j in range(
                    i, min(ready + policy.reserve_weeks + 1, snapshot.horizon)
                ):
                    if j > i:
                        for move in arriving[sku, j]:
                            if move.site == POOL:
                                pool += move.quantity
                            elif (sku, move.site) in stock:
                                stock[sku, move.site] += move.quantity
                    needed = ZERO
                    core = ZERO
                    for r in lines:
                        want = plans[j][r.key]
                        core += want
                        needed += max(ZERO, want - stock[r.key])
                        stock[r.key] = max(ZERO, stock[r.key] - want)
                    if j == ready:
                        needed = max(
                            ZERO, needed + adjusted(core, policy.output_pct) - core
                        )
                    # Упущенные продажи до готовности партии не становятся долгом.
                    if j < ready:
                        pool -= min(needed, max(ZERO, pool))
                    else:
                        desired += max(ZERO, needed - pool)
                        pool = max(ZERO, pool - needed)
            if desired and sku in snapshot.inputs.recipes:
                if sku not in rates:
                    notes.append(
                        "Для части выпуска не определена мощность. Оценка условная."
                    )
                if not lot or lot.lead_days is None:
                    notes.append("Неизвестный срок выпуска условно принят равным нулю.")
                outcome = produce(
                    state,
                    snapshot.inputs,
                    sku,
                    desired,
                    available=available,
                    rates=rates,
                )
                produced += outcome.produced
                for k, v in outcome.shortages.items():
                    gaps[k] += v
                if policy.output_pct > 0 and policy.allocation == "baseline":
                    # Дополнительная партия адресуется наблюдаемому сдвигу спроса.
                    for r in lines:
                        planned[r.key] = max(planned[r.key], expected[r.key])
            free = state.free[sku, POOL]
            wanted = {
                r.key: max(ZERO, planned[r.key] - state.free[r.key]) for r in lines
            }
            remaining = sum(wanted.values(), ZERO)
            for row in sorted(
                lines,
                key=lambda r: (
                    -value(r) if policy.allocation == "margin" else ZERO,
                    r.channel,
                ),
            ):
                want = wanted[row.key]
                volume = min(free, want)
                if (
                    policy.allocation == "proportional"
                    and remaining > free
                    and remaining
                ):
                    volume = min(
                        volume,
                        (free * want / remaining).to_integral_value(
                            rounding=ROUND_HALF_UP
                        ),
                    )
                remaining -= want
                free -= volume
                if volume:
                    transferred += volume
                    delay = row.shipping_days + (
                        scenario.shipping_delay
                        if i >= scenario.from_week and scenario.matches(row)
                        else 0
                    )
                    state.schedule(
                        Movement(
                            id=f"ship-{i}-{row.channel}",
                            sku=sku,
                            site=row.channel,
                            due=day + delay * DAY,
                            quantity=volume,
                            kind="transfer",
                        )
                    )
        state.advance(day)
        wanted_total = fulfilled = revenue = margin = ZERO
        covered_margin = None
        covered_sales = ZERO
        net = -policy.action_cost if i == 0 else ZERO
        channels = defaultdict(lambda: [ZERO, ZERO, ZERO])
        for r in snapshot.lines:
            requested = expected[r.key]
            if errors is not None:
                requested = adjusted(
                    max(ZERO, requested + errors[i].get(r.key, ZERO)), 0
                )
            sold = state.take(r.key, requested)
            returns = r.returned[i] if r.returned else ZERO
            if returns and r.restock:
                state.schedule(
                    Movement(
                        id=f"return-{i}-{r.channel}",
                        sku=r.sku,
                        site=r.channel,
                        due=day + 6 * DAY,
                        quantity=returns,
                        kind="return",
                    )
                )
            price, cost = pricing(r, scenario, i)
            delta = sold - returns
            cash = rounded(delta * price) if price is not None else None
            gross = (
                rounded(cash - cost * delta)
                if cash is not None and cost is not None
                else None
            )
            if gross is not None:
                covered_margin = (covered_margin or ZERO) + gross
                covered_sales += sold
            wanted_total += requested
            fulfilled += sold
            revenue = money_add(revenue, cash)
            margin = money_add(margin, gross)
            net = money_add(
                net,
                rounded(gross - sold * r.fee)
                if r.fee is not None and gross is not None
                else None,
            )
            entry = channels[r.channel]
            entry[0] += sold
            entry[1] += requested - sold
            entry[2] = money_add(entry[2], gross)
        state.advance(day + 6 * DAY)
        state.verify()
        weeks.append(
            WeekResult(
                day=day,
                demand=wanted_total,
                fulfilled=fulfilled,
                shortage=wanted_total - fulfilled,
                production=produced,
                transferred=transferred,
                end_stock=sum(
                    (q for (k, _), q in state.free.items() if k in groups), ZERO
                ),
                revenue=revenue,
                margin=margin,
                net=net,
                covered_margin=covered_margin,
                covered_sales=covered_sales,
                gaps=dict(gaps),
                channels=dict(channels),
                used_hours={k: v - available[k] for k, v in initial_hours.items()},
            )
        )
    return SimulationResult(
        snapshot=snapshot.id,
        policy=policy,
        weeks=tuple(weeks),
        opening_deficit=opening,
        target_offset=snapshot.target_offset,
        assumptions=tuple(dict.fromkeys(notes)),
    )
