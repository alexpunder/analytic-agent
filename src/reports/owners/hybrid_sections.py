"""Семь разделов недельного отчёта из раздельно подтверждённых источников."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

from src.reports.owners.calculations import compare
from src.reports.owners.constants import (
    COMMERCIAL_CHANNELS,
    ECONOMIC_METRICS,
    MARKETPLACE_CHANNELS,
    MARKETPLACE_METRICS,
    METRIC_SPECS,
    MONETARY_UNITS,
    PRODUCTION_METRICS,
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

HYBRID_VERSION = "owners-weekly-sources-v7"
CHECK_COVERAGE = (
    "Нет подтверждённого общего покрытия и защиты от пересечения продаж каналов"
)
NO_COMMERCIAL_PROFILE = (
    "Для каждого канала нужны сверенные правила отбора документов УНФ. "
    "Показатели заголовков передаются отдельно от возвратов и строк товаров."
)
NO_PRODUCTION_PROFILE = "Часы и труд берутся из производственного табеля."
NO_FINANCE = "Маржа рассчитана при полном покрытии рабочей выручки. У площадок заказы, реализация и начисления учитываются отдельно."
HYBRID_PRODUCTION_METRICS = (
    *PRODUCTION_METRICS,
    "recorded_hours",
    "recorded_productivity",
    "recorded_labor",
    "recorded_labor_per_item",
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
            row.dimension
            and row.dimension.kind == "store"
            and row.source.period.start == current_period.start
        ):
            stores[dim] = row.dimension
        if row.metric.startswith("expense_"):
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
            methodology_version=found.source.methodology_version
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
            historical = point(section, metric, period, channel, dimension)
            if historical.value is None or current.value is None:
                continue
            if historical.methodology_version != current.methodology_version:
                continue
            values[role] = historical
            values[f"{role}_change"] = compare(current, historical)
        return MetricSeries(current=current, **values)

    cost_reasons = {row.channel: row.reason for row in cost_audit if row.reason}

    def channels(section, scope, metrics):
        return tuple(
            ChannelRow(
                channel=channel,
                series=tuple(
                    series(section, key, channel, reason=cost_reasons[channel])
                    if channel in cost_reasons
                    and key in {"cost", "gross_margin", "margin_percent"}
                    else series(section, key, channel)
                    for key in metrics
                ),
            )
            for channel in ChannelId
            if channel in scope
        )

    def section(id_: SectionId, payload: SectionPayload, limit: str) -> SectionResult:
        block = SectionResult(
            id=id_,
            title=SECTION_TITLES[id_],
            payload=payload,
            limitations=(limit,),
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
                series=tuple(
                    series(SectionId.SUMMARY, key, reason=CHECK_COVERAGE)
                    for key in ECONOMIC_METRICS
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
                    tuple(ChannelId),
                    (*ECONOMIC_METRICS, "cost_covered_rows", "cost_revenue_coverage"),
                ),
            ),
            NO_FINANCE,
        ),
        section(
            SectionId.RETAIL,
            RetailPayload(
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
                            for key in HYBRID_PRODUCTION_METRICS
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
