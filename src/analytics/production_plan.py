"""Детерминированный недельный план производства и закупок."""

import hashlib
from collections import defaultdict
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, localcontext
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from src.analytics.demand_forecast import DemandForecast, Method
from src.analytics.demand_history import WEEK
from src.analytics.production_evidence import (
    REVIEW_VERSION,
    ExcludedReceipt,
    Location,
    LocationStock,
    ProductionControl,
    SourceAudit,
    TimingReview,
    review_timing,
)
from src.reports.owners.base import ID, Contract, Date, Exact, Text

PLAN_VERSION = "production-plan-v1"
ZERO = Decimal(0)
MAX_HORIZON = 26


def _without_retired_forecast_checks(data):
    """Открывать ранее сохранённые планы и входы без переноса снятого поля."""
    if isinstance(data, dict) and "forecast_checks" in data:
        return {key: value for key, value in data.items() if key != "forecast_checks"}
    return data


class Item(Contract):
    id: UUID
    characteristic: UUID = UUID(int=0)
    label: Text
    unit: Text
    piece: bool = False

    @property
    def key(self) -> str:
        return f"{self.id}:{self.characteristic}"


class Component(Contract):
    key: ID
    per_unit: Exact = Field(gt=0)


class Recipe(Contract):
    version_id: ID
    components: tuple[Component, ...] = Field(min_length=1, max_length=100)


class Receipt(Contract):
    id: ID
    due: Date
    quantity: Exact = Field(gt=0)
    kind: Literal["production", "purchase"]
    location: Location | None = None
    order_id: ID | None = None


class Stock(Contract):
    physical: Exact | None
    protected: Exact = Field(default=ZERO, ge=0)
    receipts: tuple[Receipt, ...] = Field(default=(), max_length=200)
    issues: tuple[Text, ...] = ()
    locations: tuple[LocationStock, ...] = ()
    location_coverage: bool = False
    excluded_receipts: tuple[ExcludedReceipt, ...] = ()

    @model_validator(mode="after")
    def unique_receipts(self):
        if len({r.id for r in self.receipts}) != len(self.receipts):
            raise ValueError("Повтор подтверждённого прихода")
        if self.location_coverage and (
            sum(s.physical for s in self.locations) != self.physical
            or sum(s.protected for s in self.locations) != self.protected
        ):
            raise ValueError("Складские остатки не сходятся с пулом")
        return self


class Lot(Contract):
    minimum: Exact = Field(default=ZERO, ge=0)
    multiple: Exact | None = Field(default=None, gt=0)
    lead_days: int | None = Field(default=None, ge=0, le=365)


class Adjustment(Contract):
    key: ID
    week: Date
    demand_delta: Exact
    reason: Text


class PlanningInputs(Contract):
    observed_at: AwareDatetime
    stock_at: Date
    scope_id: ID
    revision: ID
    items: dict[ID, Item] = Field(min_length=1, max_length=300)
    recipes: dict[ID, Recipe]
    stock: dict[ID, Stock]
    lots: dict[ID, Lot] = Field(default_factory=dict)
    manufactured_skus: tuple[ID, ...] = ()
    issues: tuple[Text, ...] = ()
    source_audits: tuple[SourceAudit, ...] = ()
    target: Location | None = None
    control: ProductionControl | None = None

    @model_validator(mode="before")
    @classmethod
    def read_previous_inputs(cls, data):
        return _without_retired_forecast_checks(data)

    @model_validator(mode="after")
    def references(self):
        if any(key != item.key for key, item in self.items.items()):
            raise ValueError("Некорректный ключ товара или характеристики")
        keys = self.items.keys()
        if (
            not (
                self.recipes.keys()
                | self.stock.keys()
                | self.lots.keys()
                | set(self.manufactured_skus)
            )
            <= keys
        ):
            raise ValueError("Вход содержит неизвестный SKU")
        if any(
            c.key not in keys
            for recipe in self.recipes.values()
            for c in recipe.components
        ):
            raise ValueError("Спецификация содержит неизвестный материал")
        return self


class Requirement(Contract):
    parent: ID
    recipe_id: ID
    quantity: Exact | None


class PlanRow(Contract):
    key: ID
    week: Date
    role: Literal["manufacture", "purchase"]
    demand: Exact | None
    opening: Exact | None
    receipts: Exact
    shortage: Exact | None
    quantity: Exact | None
    order_by: Date | None
    expected_end: Exact | None
    requirements: tuple[Requirement, ...]
    issues: tuple[Text, ...] = ()
    timing: TimingReview | None = None
    baseline: Exact | None = None
    adjustment: Exact | None = None


class ProductionPlan(Contract):
    id: ID
    version: Literal[PLAN_VERSION] = PLAN_VERSION
    forecast_id: ID
    source_revision: ID
    scope_id: ID
    source_mode: Literal["observed", "synthetic"]
    method: Method | Literal["selected"]
    forecast_versions: tuple[ID, ...] = ()
    observed_at: AwareDatetime
    stock_at: Date
    items: dict[ID, Item]
    stock: dict[ID, Stock]
    recipes: dict[ID, Recipe]
    lots: dict[ID, Lot]
    adjustments: tuple[Adjustment, ...]
    forecast_skus: tuple[ID, ...]
    rows: tuple[PlanRow, ...]
    issues: tuple[Text, ...]
    review_version: Literal["production-evidence-v1", REVIEW_VERSION] | None = None
    source_audits: tuple[SourceAudit, ...] = ()
    target: Location | None = None
    control: ProductionControl | None = None

    @model_validator(mode="before")
    @classmethod
    def read_previous_plan(cls, data):
        return _without_retired_forecast_checks(data)


def _order(roots, recipes):
    visited, visiting, order = set(), set(), []

    def visit(key):
        if key in visiting:
            raise ValueError("Цикл вложенных спецификаций")
        if key in visited:
            return
        visiting.add(key)
        if recipe := recipes.get(key):
            for component in recipe.components:
                visit(component.key)
        visiting.remove(key)
        visited.add(key)
        order.append(key)

    for key in sorted(roots):
        visit(key)
    return tuple(reversed(order))


def _lot_quantity(shortage, lot, piece):
    if shortage == 0:
        return ZERO
    target = max(shortage, lot.minimum)
    if lot.multiple is None and not piece:
        return target
    multiple = lot.multiple or Decimal(1)
    units = (target / multiple).to_integral_value(rounding=ROUND_CEILING) * multiple
    if piece and units != units.to_integral_value():
        raise ValueError("Кратность штучного SKU должна давать целое количество")
    return units


def build_production_plan(
    forecast: DemandForecast,
    inputs: PlanningInputs,
    method: Method,
    *,
    adjustments: tuple[Adjustment, ...] = (),
) -> ProductionPlan:
    """Развернуть плановый выпуск по нормам на единицу и зачесть подтверждённые приходы."""
    if (
        forecast.target_start != inputs.stock_at
        or not 1 <= forecast.horizon_weeks <= MAX_HORIZON
    ):
        raise ValueError("Остатки нужны на начало первой недели прогноза")
    weeks = tuple(
        forecast.target_start + WEEK * i for i in range(forecast.horizon_weeks)
    )
    series = [
        s for s in forecast.series if s.method == method and s.sku in inputs.items
    ]
    roots = {s.sku: {p.week_start: p.predicted_units for p in s.points} for s in series}
    if not roots or len(roots) != len(series):
        raise ValueError("Нужны уникальные прогнозы для выбранных SKU")
    changes = {(a.key, a.week): a for a in adjustments}
    if len(changes) != len(adjustments) or any(
        key not in roots or week not in weeks for key, week in changes
    ):
        raise ValueError("Корректировка должна относиться к SKU и неделе прогноза")
    order = _order(roots, inputs.recipes)
    rows = []
    opening, firm, target_opening = {}, {}, {}
    for key in order:
        stock = inputs.stock.get(key)
        opening[key] = (
            stock.physical - stock.protected
            if stock and stock.physical is not None
            else None
        )
        firm[key] = opening[key]
        target_opening[key] = None
        if inputs.target and stock and stock.location_coverage:
            target_opening[key] = sum(
                (
                    r.physical - r.protected
                    for r in stock.locations
                    if r.key == inputs.target.key
                ),
                ZERO,
            )
    with localcontext() as precision:
        precision.prec = 48
        for week in weeks:
            required = defaultdict(list)
            for key in order:
                item, balance = inputs.items[key], inputs.stock.get(key)
                issue = list(balance.issues if balance else ())
                dependent = tuple(required[key])
                baseline = roots[key].get(week) if key in roots else ZERO
                original_baseline = baseline if key in roots else None
                change = changes.get((key, week))
                if baseline is not None and change:
                    baseline += change.demand_delta
                if baseline is not None and baseline < 0:
                    baseline = ZERO
                demand = None
                if baseline is not None and all(
                    r.quantity is not None for r in dependent
                ):
                    demand = baseline + sum((r.quantity for r in dependent), ZERO)
                receipts = (
                    sum(
                        (
                            r.quantity
                            for r in balance.receipts
                            if week <= r.due < week + WEEK
                        ),
                        ZERO,
                    )
                    if balance
                    else ZERO
                )
                shortage = quantity = final = order_by = None
                recipe = inputs.recipes.get(key)
                manufacture = (
                    key in roots
                    or recipe is not None
                    or key in inputs.manufactured_skus
                )
                lot = inputs.lots.get(key, Lot())
                if demand is None:
                    issue.append("Нет прогноза или потребности родительского изделия")
                if opening[key] is None:
                    issue.append("Нет доступного остатка на начало недели")
                if demand is not None and opening[key] is not None:
                    shortage = max(ZERO, demand - opening[key] - receipts)
                    quantity = _lot_quantity(shortage, lot, item.piece)
                    final = opening[key] + receipts + quantity - demand
                    if quantity > 0 and not manufacture:
                        if lot.lead_days is not None:
                            order_by = week.fromordinal(
                                week.toordinal() - lot.lead_days
                            )
                            if order_by < inputs.stock_at:
                                issue.append(
                                    "К началу горизонта срок размещения заказа уже прошёл"
                                )
                        else:
                            issue.append("Срок поставки не задан")
                    if quantity > 0 and manufacture and recipe is None:
                        issue.append("Нет подтверждённой спецификации для сырья")
                row = PlanRow(
                    key=key,
                    week=week,
                    role="manufacture" if manufacture else "purchase",
                    demand=demand,
                    opening=opening[key],
                    receipts=receipts,
                    shortage=shortage,
                    quantity=quantity,
                    order_by=order_by,
                    expected_end=final,
                    requirements=dependent,
                    issues=tuple(dict.fromkeys(issue)),
                    baseline=original_baseline,
                    adjustment=change.demand_delta if change else None,
                )
                # Склад производства применяется только к потребности его выпуска.
                timing, firm[key], target_opening[key] = review_timing(
                    row,
                    balance,
                    firm[key],
                    target_opening[key],
                    inputs.target,
                    needs_target=bool(dependent),
                )
                rows.append(row.model_copy(update={"timing": timing}))
                opening[key] = final
                if recipe:
                    for component in recipe.components:
                        value = (
                            None
                            if quantity is None
                            else (quantity * component.per_unit).quantize(
                                Decimal("0.00000001"), rounding=ROUND_HALF_UP
                            )
                        )
                        required[component.key].append(
                            Requirement(
                                parent=key, recipe_id=recipe.version_id, quantity=value
                            )
                        )
    digest = hashlib.sha256(
        f"{PLAN_VERSION}/{REVIEW_VERSION}/{forecast.forecast_id}/{inputs.revision}/{method}/{[a.model_dump_json() for a in adjustments]}".encode()
    ).hexdigest()
    return ProductionPlan(
        id=digest,
        forecast_id=forecast.forecast_id,
        source_revision=inputs.revision,
        scope_id=inputs.scope_id,
        source_mode=forecast.mode,
        method=method,
        forecast_versions=forecast.source_versions,
        observed_at=inputs.observed_at,
        stock_at=inputs.stock_at,
        items=inputs.items,
        stock=inputs.stock,
        recipes=inputs.recipes,
        lots=inputs.lots,
        adjustments=adjustments,
        forecast_skus=tuple(sorted(roots)),
        rows=tuple(rows),
        issues=inputs.issues,
        review_version=REVIEW_VERSION,
        source_audits=inputs.source_audits,
        target=inputs.target,
        control=inputs.control,
    )
