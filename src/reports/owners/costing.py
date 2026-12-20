"""Расчёт себестоимости и прибыли из явных синтетических входов отчёта."""

from decimal import Decimal, localcontext

from src.reports.owners.calculations import Point, difference, references
from src.reports.owners.constants import CALCULATION_PRECISION, ChannelId
from src.reports.owners.inputs import (
    PROFIT_CATEGORIES,
    CostCard,
    EconomicCoverage,
    ManualInput,
)
from src.reports.owners.models import WeekPeriod


class ManualCosting:
    """Сопоставить строки реализации и расходы с периодами существующего отчёта."""

    def __init__(self, data: ManualInput, source_id: str):
        self.source = Point(refs=(source_id,))
        self.realization = {(r.domain, r.period): r for r in data.realization}
        self.expenses = {(r.domain, r.period): r for r in data.profit_expenses}
        self.domains = frozenset(
            r.domain for r in (*data.realization, *data.profit_expenses)
        )
        self.links = {(r.domain, r.sku): r.card_id for r in data.sku_links}
        self.cards: dict[str, list[CostCard]] = {}
        for card in data.cards:
            self.cards.setdefault(card.id, []).append(card)

    def cost(
        self,
        domain: ChannelId,
        period: WeekPeriod,
        revenue: Point,
        coverage: EconomicCoverage | None,
        units: Point,
    ) -> Point:
        """Вернуть точную нетто-себестоимость с привязкой к исходным событиям."""
        refs = references(revenue, self.source, units)
        if revenue.value is None:
            return Point(refs=refs, reason=revenue.reason)
        batch = self.realization.get((domain, period))
        if batch is None:
            return Point(refs=refs, reason="manual_realization_missing")
        if coverage is None or {r.event_id for r in batch.rows} != {
            event.canonical_id for event in coverage.events
        }:
            return Point(refs=refs, reason="cost_event_coverage_mismatch")
        with localcontext() as context:
            context.prec = CALCULATION_PRECISION
            net_revenue = net_units = net_cost = Decimal(0)
            for row in batch.rows:
                date = row.date if row.kind == "sale" else row.original_sale_date
                if date is None:
                    return Point(refs=refs, reason="return_original_date_missing")
                card_id = self.links.get((domain, row.sku))
                card = next(
                    (
                        c
                        for c in self.cards.get(card_id, ())
                        if c.valid.start <= date <= c.valid.end
                    ),
                    None,
                )
                if card is None:
                    return Point(refs=refs, reason="cost_card_missing")
                sign = 1 if row.kind == "sale" else -1
                net_revenue += sign * row.revenue
                net_units += sign * row.quantity
                net_cost += (
                    sign
                    * row.quantity
                    * (card.materials + card.box + card.direct_labor)
                )
            if net_revenue != revenue.value:
                return Point(refs=refs, reason="manual_revenue_mismatch")
            if units.value is not None and net_units != units.value:
                return Point(refs=refs, reason="manual_units_mismatch")
            return Point(net_cost, refs)

    def profit(self, domain: ChannelId, period: WeekPeriod, margin: Point) -> Point:
        """Вычесть полный нормализованный реестр расходов из валовой маржи канала."""
        refs = references(margin, self.source)
        if margin.value is None:
            return Point(refs=refs, reason=margin.reason)
        ledger = self.expenses.get((domain, period))
        if (
            ledger is None
            or not ledger.complete
            or {row.category for row in ledger.rows} != PROFIT_CATEGORIES
        ):
            return Point(refs=refs, reason="profit_expenses_incomplete")
        with localcontext() as context:
            context.prec = CALCULATION_PRECISION
            expenses = sum((row.amount for row in ledger.rows), Decimal(0))
        return difference(margin, Point(expenses, self.source.refs))
