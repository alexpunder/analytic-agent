"""Семь разделов недельного отчёта из раздельно подтверждённых источников."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, localcontext
from typing import Literal

from src.reports.owners.calculations import compare
from src.reports.owners.constants import (
    COMMERCIAL_CHANNELS,
    ECONOMIC_METRICS,
    MARKETPLACE_CHANNELS,
    MARKETPLACE_METRICS,
    METRIC_SPECS,
    MONETARY_UNITS,
    MVP_CHANNELS,
    PRODUCTION_METRICS,
    RASK_METRICS,
    RETAIL_METRICS,
    SECTION_TITLES,
    ChannelId,
    SectionId,
)
from src.reports.owners.models import (
    ChannelCostAudit,
    ChannelEconomicsPayload,
    ChannelRow,
    CommercialChannelsPayload,
    DimensionRef,
    EntityRow,
    MarketplacesPayload,
    MethodologyPayload,
    MetricSeries,
    MonthPeriod,
    OwnerReport,
    ProductionProductsPayload,
    ReportContext,
    ReportMetric,
    RetailPayload,
    SectionPayload,
    SectionResult,
    SourceRef,
    SummaryPayload,
    WeekPeriod,
)
from src.reports.owners.workbooks import COST_PILOT_VERSION, COST_VERSION

HYBRID_VERSION = "owners-weekly-sources-v15"
REVENUE_VERSION = "weekly-channel-revenue-v1"
CHECK_COVERAGE = (
    "В сводке используются рабочие продажи по первичному источнику каждого канала."
)
REVENUE_SCOPE = (
    ChannelId.RETAIL,
    ChannelId.ONLINE,
    ChannelId.WHOLESALE,
    ChannelId.GOLDEN_APPLE,
    ChannelId.WB,
    ChannelId.OZON,
    ChannelId.YANDEX,
)
ONEC_SHIPMENT_CHANNELS = (ChannelId.ONLINE, ChannelId.WHOLESALE, ChannelId.GOLDEN_APPLE)
NO_COMMERCIAL_PROFILE = (
    "Для каждого канала нужны сверенные правила отбора документов УНФ. "
    "Показатели заголовков передаются отдельно от возвратов и строк товаров."
)
NO_PRODUCTION_PROFILE = "Часы и труд берутся из производственного табеля."
NO_FINANCE = (
    "Маржа по всему каналу показана при полном покрытии. Частичная оценка использует "
    "только строки с известной себестоимостью. У площадок заказы, реализация "
    "и начисления учитываются отдельно."
)
HYBRID_PRODUCTION_METRICS = (
    *PRODUCTION_METRICS,
    "recorded_output_units",
    "recorded_hours",
    "recorded_productivity",
    "recorded_labor",
    "recorded_labor_per_item",
)
TIMESHEET_COMPARISON_METRICS = (
    "timesheet_reference_hours",
    "timesheet_reference_delta",
)


@dataclass(frozen=True)
class WeeklyObservation:
    """Значение подтверждено конкретным срезом источника."""

    channel: ChannelId | Literal["production", "retail_online"]
    metric: str
    value: Decimal | int
    source: SourceRef
    dimension: DimensionRef | None = None
    related_sources: tuple[SourceRef, ...] = ()
    primary_revenue: bool = False


def build_hybrid_report(
    context: ReportContext,
    *,
    report_id: str,
    created_at: datetime,
    sources: tuple[SourceRef, ...],
    observations: tuple[WeeklyObservation, ...],
    revision: int = 1,
    parent_id: str | None = None,
    cost_audit: tuple[ChannelCostAudit, ...] = (),
) -> OwnerReport:
    """Представить показатели, сопоставимые сравнения и подтверждённые частичные итоги."""
    available = {}
    stores = {}
    areas = {}
    products = {}
    stock_items = {}
    expenses = []
    current_period = context.periods.current
    scope = REVENUE_SCOPE
    report_periods = (
        current_period,
        context.periods.previous,
        context.periods.year_ago,
    )
    revenues = {}
    for row in observations:
        if row.source.period is None or any(
            source.data_status != "complete"
            for source in (row.source, *row.related_sources)
        ):
            raise ValueError("Показатель требует источника за известный период")
        dim = row.dimension.id if row.dimension else None
        key = (row.channel, row.metric, row.source.period.start, dim)
        if key in available:
            raise ValueError("Повтор показателя источника")
        available[key] = row
        if (
            row.primary_revenue
            and row.channel in scope
            and row.source.mode == "live"
            and any(
                p
                and (p.start, p.end) == (row.source.period.start, row.source.period.end)
                for p in report_periods
            )
            and row.dimension is None
        ):
            revenues[row.channel, row.source.period.start] = row
        if (
            row.dimension
            and row.dimension.kind == "store"
            and row.source.period.start == current_period.start
        ):
            stores[dim] = row.dimension
        if row.metric.startswith("expense_") and row.source.period == current_period:
            expenses.append(row)
        if (
            row.dimension
            and row.dimension.kind == "area"
            and row.source.period.start == current_period.start
        ):
            areas[dim] = row.dimension
        if (
            row.dimension
            and row.dimension.kind == "product"
            and row.source.period.start == current_period.start
        ):
            target = stock_items if row.metric == "physical_stock" else products
            target[dim] = row.dimension

    def point(
        section,
        metric,
        period,
        channel=None,
        dimension=None,
        reason="Нет подтверждённого значения",
    ):
        dim = dimension.id if dimension else None
        key = (channel, metric, period.start, dim)
        found = available.get(key)
        unit = METRIC_SPECS[metric][1]
        # Источник для пустой ячейки тоже показываем, если этот канал подключён.
        refs = (
            tuple(
                source.id
                for source in sources
                if source.period
                and source.period.start == period.start
                and any(
                    binding.key == source.binding_key and binding.domain == channel
                    for binding in context.bindings
                )
            )
            if channel
            else ()
        )
        return ReportMetric(
            id=f"{section}/{channel or 'all'}/{dim or '-'}/{metric}/{period.start}",
            definition_id=metric,
            value=found.value if found else None,
            unit=unit,
            currency="RUB" if unit in MONETARY_UNITS else None,
            channel=channel if isinstance(channel, ChannelId) else None,
            dimension=dimension,
            period=period,
            # Пилот меняет период применимости цены, формула и книга
            # в границах снимка остаются общими. В SourceRef сохраняем признак оценки.
            methodology_version=COST_VERSION
            if found and found.source.methodology_version == COST_PILOT_VERSION
            else found.source.methodology_version
            if found
            else HYBRID_VERSION,
            data_status="complete" if found else "unavailable",
            reason=None if found else reason,
            source_refs=tuple(
                dict.fromkeys(
                    source.id for source in (found.source, *found.related_sources)
                )
            )
            if found
            else refs,
        )

    def series(
        section,
        metric,
        channel=None,
        dimension=None,
        reason="Нет подтверждённого значения",
    ):
        current = point(section, metric, current_period, channel, dimension, reason)
        values = {}
        for role in ("previous", "year_ago"):
            period = getattr(context.periods, role)
            if period is None:
                continue
            if (
                isinstance(current_period, MonthPeriod)
                and current_period.partial
                and period.end.day != current_period.end.day
            ):
                continue
            historical = point(section, metric, period, channel, dimension)
            if historical.value is None:
                continue
            if current.value is None:
                if not (
                    (channel == "production" and metric in HYBRID_PRODUCTION_METRICS)
                    or historical.methodology_version == COST_VERSION
                ):
                    continue
                if not values:
                    current = current.model_copy(
                        update={"methodology_version": historical.methodology_version}
                    )
            if historical.methodology_version != current.methodology_version:
                continue
            if role == "year_ago" and period == context.periods.previous:
                historical = historical.model_copy(update={"id": historical.id + "/y"})
            values[role] = historical
            if (
                current.value is not None
                and not metric.startswith("recorded_")
                and metric
                not in {
                    "cost_covered_rows",
                    "gross_margin_covered_rows",
                    "margin_percent_covered_rows",
                }
            ):
                values[f"{role}_change"] = compare(current, historical)
        return MetricSeries(current=current, **values)

    def revenue_point(period, channels, definition="revenue", variant=""):
        rows = [revenues[channel, period.start] for channel in channels]
        selected = point(
            SectionId.SUMMARY,
            definition,
            period,
            reason="weekly_revenue_scope_incomplete",
        )
        if not rows:
            return selected
        with localcontext() as precision:
            precision.prec = 64
            amount = sum((Decimal(row.value) for row in rows), Decimal(0))
        return ReportMetric.model_validate(
            selected.model_dump()
            | {
                "id": selected.id + variant,
                "value": amount,
                "data_status": "complete",
                "methodology_version": REVENUE_VERSION,
                "reason": None,
                "source_refs": tuple(row.source.id for row in rows),
            }
        )

    included = tuple(
        channel for channel in scope if (channel, current_period.start) in revenues
    )
    missing = tuple(channel for channel in scope if channel not in included)
    comparable = {}
    for role in ("previous", "year_ago"):
        old_period = getattr(context.periods, role)
        if old_period is None:
            continue
        if (
            isinstance(current_period, MonthPeriod)
            and current_period.partial
            and old_period.end.day != current_period.end.day
        ):
            continue
        matching = tuple(
            channel
            for channel in included
            if (prior := revenues.get((channel, old_period.start))) is not None
            and prior.source.scope_id
            == revenues[channel, current_period.start].source.scope_id
            and prior.source.methodology_version
            == revenues[channel, current_period.start].source.methodology_version
        )
        if matching:
            present = revenue_point(current_period, matching, variant=f"/{role}")
            earlier = revenue_point(old_period, matching, variant=f"/{role}")
            comparable[role] = (
                matching,
                (
                    MetricSeries(
                        current=present,
                        **{role: earlier, f"{role}_change": compare(present, earlier)},
                    ),
                ),
            )

    # Отдельная база по работающим точкам. Закрытые магазины остаются в итоге всей розницы.
    store_changes = {}
    for role in ("previous", "year_ago"):
        old_period = getattr(context.periods, role)
        if old_period is None or (
            isinstance(current_period, MonthPeriod)
            and current_period.partial
            and current_period.end.day != old_period.end.day
        ):
            continue
        members = tuple(
            key
            for key, store in stores.items()
            if "выездн" not in store.label.casefold()
            and all(
                (ChannelId.RETAIL, "revenue", p.start, key) in available
                for p in (current_period, old_period)
            )
        )
        if not members:
            continue
        dimension = DimensionRef(
            kind="coverage", id="stores-" + role, label="Общие работающие магазины"
        )
        pair = []
        for span in (current_period, old_period):
            items = [
                available[ChannelId.RETAIL, "revenue", span.start, key]
                for key in members
            ]
            ref = items[0].source
            if any(x.source.id != ref.id for x in items):
                break
            pair.append(
                ReportMetric(
                    id=f"retail/common/{role}/{span.start}",
                    definition_id="revenue",
                    value=sum(x.value for x in items),
                    unit=METRIC_SPECS["revenue"][1],
                    currency="RUB",
                    period=span,
                    channel=ChannelId.RETAIL,
                    dimension=dimension,
                    methodology_version=ref.methodology_version,
                    data_status="complete",
                    source_refs=(ref.id,),
                )
            )
        if (
            len(pair) == 2
            and pair[0].methodology_version == pair[1].methodology_version
        ):
            store_changes[
                "comparable_previous_ids"
                if role == "previous"
                else "comparable_store_ids"
            ] = members
            store_changes[f"comparable_{role}"] = (
                MetricSeries(
                    current=pair[0], **{role: pair[1], role + "_change": compare(*pair)}
                ),
            )

    cost_reasons = {row.channel: row.reason for row in cost_audit if row.reason}
    pilot_cost_notes = tuple(
        source.limitations[0]
        for source in sources
        if source.binding_key == "owner-calculator"
        and source.methodology_version == COST_PILOT_VERSION
        and source.limitations
    )
    rask_channels = {
        binding.domain
        for binding in context.bindings
        if binding.key.startswith("rask-")
    }

    def channels(section, scope, metrics):
        return tuple(
            ChannelRow(
                channel=channel,
                series=tuple(
                    series(section, key, channel, reason=cost_reasons[channel])
                    if channel in cost_reasons
                    and key in {"cost", "gross_margin", "margin_percent"}
                    else series(section, key, channel)
                    for key in (
                        (
                            "revenue",
                            "rask_cost",
                            "rask_gross_margin",
                            "rask_margin_percent",
                            "rask_operating_profit",
                            "rask_ebitda",
                        )
                        if section == SectionId.CHANNEL_ECONOMICS
                        and channel in rask_channels
                        else (*metrics, *RASK_METRICS)
                        if section == SectionId.MARKETPLACES
                        and channel in rask_channels
                        else metrics
                    )
                ),
            )
            for channel in ChannelId
            if channel in scope
        )

    def section(id_: SectionId, payload: SectionPayload, *limits: str) -> SectionResult:
        block = SectionResult(
            id=id_,
            title=SECTION_TITLES[id_],
            payload=payload,
            limitations=limits,
        )
        metrics = tuple(
            item
            for row in block.metric_series()
            for item in (row.current, row.previous, row.year_ago)
            if item
        )
        refs = tuple(dict.fromkeys(ref for item in metrics for ref in item.source_refs))
        return block.model_copy(
            update={
                "status": "ready",
                "source_refs": refs,
                "data_status": "partial"
                if any(item.value is not None for item in metrics)
                else "unavailable",
            }
        )

    sections = (
        section(
            SectionId.SUMMARY,
            SummaryPayload(
                total_channels=included,
                missing_revenue_channels=missing,
                previous_channels=comparable.get("previous", ((), ()))[0],
                year_ago_channels=comparable.get("year_ago", ((), ()))[0],
                comparable_previous=comparable.get("previous", ((), ()))[1],
                comparable_year_ago=comparable.get("year_ago", ((), ()))[1],
                stock_at=current_period.end + timedelta(days=1)
                if stock_items
                else None,
                stock_items=tuple(
                    EntityRow(
                        entity=item,
                        series=(
                            series(
                                SectionId.SUMMARY, "physical_stock", "inventory", item
                            ),
                        ),
                    )
                    for item in stock_items.values()
                ),
                series=(
                    MetricSeries(
                        current=revenue_point(
                            current_period, scope if not missing else ()
                        )
                    ),
                    MetricSeries(
                        current=revenue_point(
                            current_period, included, "covered_revenue"
                        )
                    ),
                    *(
                        series(SectionId.SUMMARY, key, reason=CHECK_COVERAGE)
                        for key in ECONOMIC_METRICS
                        if key != "revenue"
                    ),
                )
                + (
                    series(
                        SectionId.SUMMARY,
                        "onec_shipment_revenue",
                        "shipments",
                        reason="Не подтверждено раздельное покрытие ИМ, опта и ЗЯ",
                    ),
                    series(
                        SectionId.SUMMARY,
                        "physical_stock",
                        "inventory",
                        reason="Нет подтверждённых остатков выбранного ассортимента",
                    ),
                ),
            ),
            CHECK_COVERAGE,
        ),
        section(
            SectionId.CHANNEL_ECONOMICS,
            ChannelEconomicsPayload(
                cost_audit=cost_audit,
                rows=channels(
                    SectionId.CHANNEL_ECONOMICS,
                    MVP_CHANNELS,
                    (
                        *ECONOMIC_METRICS,
                        "cost_covered_rows",
                        "cost_revenue_coverage",
                        "gross_margin_covered_rows",
                        "margin_percent_covered_rows",
                    ),
                ),
            ),
            NO_FINANCE,
            *pilot_cost_notes,
        ),
        section(
            SectionId.RETAIL,
            RetailPayload(
                **store_changes,
                series=tuple(
                    series(SectionId.RETAIL, key, ChannelId.RETAIL)
                    for key in RETAIL_METRICS
                ),
                stores=tuple(
                    EntityRow(
                        entity=store,
                        series=tuple(
                            series(SectionId.RETAIL, key, ChannelId.RETAIL, store)
                            for key in RETAIL_METRICS
                        ),
                    )
                    for store in stores.values()
                ),
            ),
            "Рабочая розница УНФ: подарочные сертификаты исключены, количество включает учтённые услуги.",
        ),
        section(
            SectionId.MARKETPLACES,
            MarketplacesPayload(
                rows=channels(
                    SectionId.MARKETPLACES,
                    MARKETPLACE_CHANNELS,
                    (
                        *MARKETPLACE_METRICS,
                        "delivered_units",
                        "returned_units",
                        "delivered_value",
                        "realization_after_all_discounts",
                        "accrual_net_rub",
                    ),
                ),
                expense_series=tuple(
                    series(
                        SectionId.MARKETPLACES, row.metric, row.channel, row.dimension
                    )
                    for row in expenses
                ),
            ),
            NO_FINANCE,
        ),
        section(
            SectionId.COMMERCIAL_CHANNELS,
            CommercialChannelsPayload(
                rows=channels(
                    SectionId.COMMERCIAL_CHANNELS,
                    COMMERCIAL_CHANNELS,
                    (
                        "revenue",
                        "shipment_documents",
                        "units",
                        "clients",
                        "average_shipment",
                        "revenue_per_client",
                        "top5_share",
                    ),
                ),
            ),
            NO_COMMERCIAL_PROFILE,
        ),
        section(
            SectionId.PRODUCTION_PRODUCTS,
            ProductionProductsPayload(
                series=tuple(
                    series(
                        SectionId.PRODUCTION_PRODUCTS,
                        key,
                        "production",
                        reason=NO_PRODUCTION_PROFILE,
                    )
                    for key in (
                        "production_order_assemblies",
                        *HYBRID_PRODUCTION_METRICS,
                        "timesheet_unallocated_hours",
                    )
                ),
                areas=tuple(
                    EntityRow(
                        entity=area,
                        series=tuple(
                            series(
                                SectionId.PRODUCTION_PRODUCTS,
                                key,
                                "production",
                                area,
                                NO_PRODUCTION_PROFILE,
                            )
                            for key in (
                                *HYBRID_PRODUCTION_METRICS,
                                *TIMESHEET_COMPARISON_METRICS,
                            )
                        ),
                    )
                    for area in areas.values()
                ),
                retail_online_top=tuple(
                    EntityRow(
                        entity=product,
                        series=tuple(
                            series(
                                SectionId.PRODUCTION_PRODUCTS,
                                key,
                                "retail_online",
                                product,
                            )
                            for key in ("revenue", "units")
                        ),
                    )
                    for product in products.values()
                ),
                sku_mapping_version="onec-native-item-id-v1" if products else None,
            ),
            NO_PRODUCTION_PROFILE,
        ),
        SectionResult(
            id=SectionId.METHODOLOGY,
            title=SECTION_TITLES[SectionId.METHODOLOGY],
            status="ready",
            data_status="complete",
            source_refs=tuple(source.id for source in sources),
            payload=MethodologyPayload(
                exclusions=(
                    "Происхождение фиксируется отдельно по каждому источнику и периоду.",
                    CHECK_COVERAGE,
                    NO_FINANCE,
                    NO_COMMERCIAL_PROFILE,
                    NO_PRODUCTION_PROFILE,
                    "Сравнения доступны для одинаковой технической методики. Рабочие кабинеты требуют контрольной сверки.",
                )
            ),
        ),
    )
    return OwnerReport(
        id=report_id,
        context=context,
        created_at=created_at,
        revision=revision,
        parent_id=parent_id,
        status="ready",
        data_status="partial",
        sections=sections,
        sources=sources,
    )
