"""Складская прослеживаемость и консервативная проверка срока исполнения."""

from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from src.analytics.demand_history import WEEK
from src.reports.owners.base import ID, Contract, Date, Exact, Text

ZERO = Decimal(0)
REVIEW_VERSION = "production-evidence-v2"


class Location(Contract):
    organization: UUID
    warehouse: UUID
    warehouse_label: Text | None = None

    @property
    def key(self):
        return (self.organization, self.warehouse)


class LocationStock(Location):
    physical: Exact
    protected: Exact


class ExcludedReceipt(Contract):
    id: ID
    due: Date | None
    quantity: Exact
    reason: Text
    location: Location


class SourceAudit(Contract):
    projection: ID
    responses: int
    rows: int
    digest: ID


class ProductionControlLine(Contract):
    document: ID
    sku: ID
    location: Location
    document_units: Exact | None
    register_units: Exact | None


class ProductionControl(Contract):
    week: Date
    state: Literal["matched", "mismatch", "no_activity", "unavailable"]
    documents: int = 0
    item_movements: int = 0
    mismatches: int = 0
    source: Text
    lines: tuple[ProductionControlLine, ...] = ()
    material_locations: tuple[Location, ...] = ()


class TimingReview(Contract):
    need_by: Date
    firm_opening: Exact | None
    arrivals_by_need: Exact
    arrivals_later: Exact
    early_gap: Exact | None
    available_on: Date | None
    target_opening: Exact | None = None
    target_arrivals_by_need: Exact | None = None
    target_gap: Exact | None = None
    state: Literal[
        "covered_in_pool",
        "covered_at_target",
        "needs_transfer",
        "same_day_unverified",
        "late",
        "uncovered",
        "unverified",
    ]


def review_timing(row, stock, firm_opening, target_opening, target, *, needs_target):
    """Принять недельный спрос на понедельник как стресс-сценарий сроков."""
    arrivals = defaultdict(Decimal)
    local = defaultdict(Decimal)
    for receipt in stock.receipts if stock else ():
        if row.week <= receipt.due < row.week + WEEK:
            arrivals[receipt.due] += receipt.quantity
            if target and receipt.location and receipt.location.key == target.key:
                local[receipt.due] += receipt.quantity
    by_need = arrivals[row.week]
    later = sum(arrivals.values(), ZERO) - by_need
    local_by_need = local[row.week] if target and needs_target else None
    early_gap = available_on = target_gap = None
    state = "unverified"
    if row.demand is not None and firm_opening is not None:
        early_gap = max(ZERO, row.demand - firm_opening)
        if target_opening is not None and needs_target:
            target_gap = max(ZERO, row.demand - target_opening)
        if early_gap:
            remaining = early_gap
            for day, amount in sorted(arrivals.items()):
                remaining -= amount
                if remaining <= 0:
                    available_on = day
                    break
            state = "late" if available_on else "uncovered"
            if available_on == row.week:
                state = "same_day_unverified"
        elif needs_target and target and target_gap is not None:
            state = "needs_transfer" if target_gap else "covered_at_target"
        elif target is None or not needs_target:
            state = "covered_in_pool"
    timing = TimingReview(
        need_by=row.week,
        firm_opening=firm_opening,
        arrivals_by_need=by_need,
        arrivals_later=later,
        early_gap=early_gap,
        available_on=available_on,
        target_opening=target_opening if needs_target else None,
        target_arrivals_by_need=local_by_need,
        target_gap=target_gap,
        state=state,
    )
    firm_end = (
        None
        if row.demand is None or firm_opening is None
        else firm_opening + by_need + later - row.demand
    )
    target_end = (
        None
        if row.demand is None or target_opening is None
        else target_opening + sum(local.values(), ZERO) - row.demand
    )
    return timing, firm_end, target_end
