"""Единое состояние ресурсов для всех каналов и групп. Количество в базовых единицах."""

from collections import defaultdict
from datetime import date
from decimal import Decimal as D
from typing import Annotated, Literal

from pydantic import Field, model_validator

from src.analytics.capacity import ResourceCapacity
from src.analytics.production_plan import PlanningInputs, _order
from src.reports.owners.base import ID, Contract, Date, Exact, require_unique
from src.reports.owners.constants import ChannelId

Amount = Annotated[Exact, Field(ge=0)]
Series = Annotated[tuple[Amount, ...], Field(min_length=1, max_length=52)]
POOL = "pool"


class SalesLine(Contract):
    """План исполнения нетто по одному SKU и каналу. Отдельные возвраты только сверх плана."""

    sku: ID
    channel: ChannelId
    units: Series
    price: Amount | None = None
    cost: Amount | None = None
    fee: Amount | None = None
    dedicated: Amount = D(0)
    shipping_days: int = Field(default=0, ge=0, le=365)
    returned: tuple[Amount, ...] = ()
    restock: bool = False

    @property
    def key(self):
        return self.sku, self.channel


class Movement(Contract):
    id: ID
    sku: ID
    due: Date
    quantity: Amount
    site: ID = POOL
    kind: Literal["purchase", "production", "transfer", "return"]


class BusinessSnapshot(Contract):
    version: Literal["business-v1"] = "business-v1"
    id: ID
    report_id: ID
    catalog_id: ID
    forecast_ids: tuple[ID, ...]
    inputs: PlanningInputs
    lines: tuple[SalesLine, ...] = Field(min_length=1)
    target_offset: int = Field(default=0, ge=0, le=51)
    assumptions: tuple[str, ...] = ()
    synthetic: bool = False
    capacity: tuple[ResourceCapacity, ...] = ()

    @property
    def horizon(self):
        return len(self.lines[0].units)

    @model_validator(mode="after")
    def consistent(self):
        require_unique([line.key for line in self.lines], "канал и товар")
        if self.inputs.stock_at.weekday() or self.target_offset >= self.horizon:
            raise ValueError(
                "Начало должно совпадать с понедельником, цель внутри интервала"
            )
        require_unique([x.site for x in self.capacity], "график участка")
        for area in self.capacity:
            if (
                len(area.hours) != self.horizon
                or not area.rates.keys() <= self.inputs.items.keys()
            ):
                raise ValueError("График не соответствует ассортименту или периоду")
        keys = set()
        for line in self.lines:
            if len(line.units) != self.horizon or (
                line.returned and len(line.returned) != self.horizon
            ):
                raise ValueError("Горизонты не совпадают")
            if (
                line.sku not in self.inputs.items
                or not self.inputs.items[line.sku].piece
            ):
                raise ValueError("Не подтверждена единица изделия")
            keys.add(line.sku)
        for key in _order(keys, self.inputs.recipes):
            if key not in self.inputs.stock or self.inputs.stock[key].physical is None:
                raise ValueError("Не подтверждён остаток изделия или сырья")
        return self


class BusinessState:
    """Регистр доступных остатков. Списание происходит при отправке, зачисление по дате."""

    def __init__(self, snapshot: BusinessSnapshot):
        self.day = snapshot.inputs.stock_at
        self.free = defaultdict(D)
        self.debt = defaultdict(D)
        self.initial = {}
        self.pending = defaultdict(list)
        self.ids = set()
        self.consumed = defaultdict(D)
        self.received = defaultdict(D)
        self.moving = defaultdict(D)
        target = snapshot.inputs.target
        for key, stock in snapshot.inputs.stock.items():
            if stock.physical is None:
                continue
            if target:
                if not stock.location_coverage:
                    raise ValueError("Не определён склад ресурса")
                value = sum(
                    (
                        location.physical - location.protected
                        for location in stock.locations
                        if location.key == target.key
                    ),
                    D(0),
                )
            else:
                value = stock.physical - stock.protected
            self.free[key, POOL] = max(value, D(0))
            self.debt[key, POOL] = max(-value, D(0))
            self.initial[key] = value
            for receipt in stock.receipts:
                if (
                    receipt.due < self.day
                    or target
                    and (not receipt.location or receipt.location.key != target.key)
                ):
                    continue
                self.schedule(
                    Movement(
                        id=receipt.id,
                        sku=key,
                        due=receipt.due,
                        quantity=receipt.quantity,
                        kind=receipt.kind,
                    )
                )
        for line in snapshot.lines:
            self.free[line.key] = line.dedicated
            self.initial[line.sku] += line.dedicated

    def schedule(self, movement):
        """Запланировать приход или отправить в путь имеющийся товар ровно один раз."""
        key = (movement.sku, movement.id)
        if (
            key in self.ids
            or movement.due < self.day
            or movement.sku not in self.initial
        ):
            raise ValueError(
                "Повтор, неизвестная позиция или недопустимая дата движения"
            )
        if movement.kind == "transfer":
            if (
                movement.site == POOL
                or self.free[movement.sku, POOL] < movement.quantity
            ):
                raise ValueError("Невозможно переместить запас")
            self.free[movement.sku, POOL] -= movement.quantity
            self.moving[movement.sku] += movement.quantity
        self.ids.add(key)
        self.pending[movement.due].append(movement)

    def advance(self, day: date):
        """Зачесть события по указанную дату включительно. Сначала погасить исходный разрыв."""
        if day < self.day:
            raise ValueError("Дата расчёта уже прошла")
        for d in sorted(d for d in self.pending if d <= day):
            for m in self.pending.pop(d):
                k = m.sku, m.site
                paid = min(self.debt[k], m.quantity)
                self.debt[k] -= paid
                self.free[k] += m.quantity - paid
                if m.kind == "transfer":
                    self.moving[m.sku] -= m.quantity
                else:
                    self.received[m.sku] += m.quantity
        self.day = day

    def take(self, key, quantity):
        """Списать только доступную часть, вернуть объём исполнения."""
        if quantity < 0:
            raise ValueError("Отрицательное списание")
        used = min(quantity, self.free[key])
        self.consumed[key[0]] += used
        self.free[key] -= used
        return used

    def verify(self):
        """Проверить начальный баланс, внешние движения, товар в пути и остатки по каждому SKU."""
        totals = defaultdict(D)
        for key, qty in self.free.items():
            if qty < 0:
                raise ValueError("Отрицательная доступность")
            totals[key[0]] += qty - self.debt[key]
        for k, initial in self.initial.items():
            if (
                initial + self.received[k] - self.consumed[k]
                != totals[k] + self.moving[k]
            ):
                raise ValueError("Нарушен материальный баланс")
