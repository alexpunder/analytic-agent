"""Себестоимость по рабочим товарным строкам и явным карточкам калькулятора."""

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, localcontext

from src.integrations.onec.odata_products import CostSale
from src.reports.owners.calculations import rounded
from src.reports.owners.constants import (
    CALCULATION_PRECISION,
    COST_REVENUE_MISMATCH,
    MAX_ROWS,
    ChannelId,
)
from src.reports.owners.models import (
    ChannelCostAudit,
    CostGap,
    MonthPeriod,
    ReportPeriod,
)
from src.reports.owners.workbooks import CostBook, CostProfile, normalized

ZERO = Decimal(0)
COFFEE_COST = Decimal("0.25")


@dataclass(frozen=True)
class CostResult:
    direct_cost: Decimal
    coverage: Decimal | None
    covered_margin: Decimal | None
    covered_margin_percent: Decimal | None
    missing_count: int
    net_cost: Decimal | None
    gross_margin: Decimal | None
    margin_percent: Decimal | None
    reason: str | None
    audit: ChannelCostAudit


def calculate_costs(
    sales: tuple[CostSale, ...],
    observed_revenue: dict[ChannelId, Decimal],
    book: CostBook,
    profile: CostProfile,
    period: ReportPeriod,
    *,
    costs: dict | None = None,
    comparison_for: ReportPeriod | None = None,
) -> dict[ChannelId, CostResult]:
    """Оценить затраты по SKU и сверить базу выручки с текущим снимком УНФ."""
    through = profile.pilot_through or profile.valid_through
    # На пилоте допускаем одну пару соседних месяцев в единых ценах
    # калькулятора, если для него явно задан период пилотного использования.
    prior_month = (
        profile.pilot_through is not None
        and isinstance(comparison_for, MonthPeriod)
        and comparison_for.kind == "month"
        and comparison_for.start == profile.valid_from
        and comparison_for.end <= through
        and period == comparison_for.comparable(comparison_for.previous_start)
    )
    if (
        not prior_month
        and not profile.valid_from <= period.start <= period.end <= through
    ):
        raise ValueError("Профиль калькулятора не покрывает весь период отчёта")
    by_id = {(link.channel, link.item): link for link in profile.links}
    if len(by_id) != len(profile.links) or any(
        normalized(link.card) not in book.cards for link in profile.links
    ):
        raise ValueError(
            "Карта SKU неоднозначна или ссылается на отсутствующую карточку"
        )
    if any(
        normalized(box) not in book.boxes for box in profile.reseller_packs.values()
    ):
        raise ValueError("Карта упаковки ссылается на отсутствующую цену")
    known_items = defaultdict(list)
    for link in profile.links:
        known_items[link.item].append(link)
    shared = {
        item: links[0]
        for item, links in known_items.items()
        if all(
            link.factor == link.divisor
            and normalized(link.card) == normalized(links[0].card)
            and normalized(link.label) == normalized(links[0].label)
            for link in links
        )
    }
    grouped = defaultdict(list)
    for row in sales:
        grouped[row.channel].append(row)
    results = {}
    with localcontext() as precision:
        precision.prec = CALCULATION_PRECISION
        for channel, rows in grouped.items():
            revenue = observed_revenue.get(channel)
            direct, covered, basis, fallback = ZERO, ZERO, ZERO, ZERO
            missing = []
            fallback_count = 0
            for row in rows:
                link = (
                    by_id.get((channel, row.item))
                    or by_id.get((None, row.item))
                    or shared.get(row.item)
                )
                amount = None
                if row.coffee:
                    amount = row.revenue * COFFEE_COST
                elif (
                    channel == ChannelId.WHOLESALE
                    and row.item in profile.wholesale_at_revenue
                ):
                    # Отдельные коробки СТМ и этикетки по цене продажи.
                    amount = row.revenue
                elif (
                    channel == ChannelId.GOLDEN_APPLE
                    and row.item in profile.reseller_packs
                    and row.units is not None
                ):
                    amount = (
                        row.units
                        * book.boxes[normalized(profile.reseller_packs[row.item])]
                    )
                elif (
                    link
                    and normalized(link.label) == normalized(row.label)
                    and row.units is not None
                ):
                    materials, box = book.cards[normalized(link.card)]
                    amount = (
                        row.units
                        * (materials + box + book.labor)
                        * link.factor
                        / link.divisor
                    )
                elif (
                    row.kind == "Услуга" or row.item in profile.weighted_cost_items
                ) and row.revenue:
                    fallback += row.revenue
                    fallback_count += 1
                    continue
                if amount is None:
                    if row.revenue or row.units:
                        missing.append(row)
                    continue
                if costs is not None:
                    costs[channel, row.item] = rounded(amount)
                direct += amount
                basis += row.revenue
                covered += max(ZERO, row.revenue)
            # Положительное покрытие в доле положительных строк, возвраты сохраняют знак в стоимости.
            positive = sum((max(ZERO, row.revenue) for row in rows), ZERO)
            coverage = rounded(100 * covered / positive) if positive else None
            valid = (
                revenue is not None
                and sum((row.revenue for row in rows), ZERO) == revenue
            )
            reason = None
            if not valid:
                reason = COST_REVENUE_MISMATCH
            elif missing:
                reason = "cost_sku_unpriced"
            elif fallback_count and (basis <= 0 or direct < 0):
                reason = "cost_indirect_basis_missing"
            net_cost = (
                rounded(
                    direct + fallback * direct / basis
                    if fallback_count and reason is None
                    else direct
                )
                if reason is None
                else None
            )
            margin = (
                rounded(revenue - net_cost)
                if net_cost is not None and revenue is not None
                else None
            )
            direct_cost = rounded(direct)
            covered_margin = (
                rounded(basis - direct_cost) if valid and covered > 0 else None
            )
            results[channel] = CostResult(
                direct_cost=direct_cost,
                coverage=coverage,
                covered_margin=covered_margin,
                covered_margin_percent=rounded(100 * covered_margin / basis)
                if covered_margin is not None and basis > 0
                else None,
                net_cost=net_cost,
                gross_margin=margin,
                margin_percent=rounded(100 * margin / revenue)
                if margin is not None and revenue
                else None,
                missing_count=len(missing),
                reason=reason,
                audit=ChannelCostAudit(
                    channel=channel,
                    known_revenue=basis,
                    uncovered_count=len(missing),
                    reason=reason,
                    gaps=tuple(
                        CostGap(
                            sku=str(row.item),
                            label=row.label.strip()[:500] or "Без названия",
                            revenue=row.revenue,
                            reason=(
                                "Нет сопоставимого количества в штуках"
                                if row.units is None
                                else "Нет цены или привязки к карточке калькулятора"
                            ),
                        )
                        for row in sorted(
                            missing, key=lambda gap: (-abs(gap.revenue), gap.item)
                        )[:MAX_ROWS]
                    ),
                ),
            )
    return results
