"""Контракты полного отчёта. Валидация связей не заменяет расчёты и сверку источника."""

from calendar import monthrange
from datetime import date, timedelta
from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, StrictBool, StrictInt, model_validator

from src.reports.owners.base import (
    ID,
    Contract,
    Currency,
    Date,
    Exact,
    Text,
    require_unique,
)
from src.reports.owners.constants import (
    ANALYSIS_POLICY_VERSION,
    COMMERCIAL_CHANNELS,
    LAYOUT_VERSION,
    MARKETPLACE_CHANNELS,
    MAX_FACTS,
    MAX_ROWS,
    MAX_SERIES,
    MAX_SOURCES,
    METRIC_SPECS,
    MONETARY_UNITS,
    SCHEMA_VERSION,
    SECTION_ORDER,
    TIMEZONE,
    TOP_PRODUCTS,
    ChannelId,
    DemoScenario,
    SectionId,
    Unit,
)
from src.reports.owners.policies import ReportPolicy

DataStatus = Literal["complete", "partial", "unavailable"]
RunStatus = Literal["pending", "running", "ready", "failed"]
Mode = Literal["mock", "live"]
ReportMode = Literal["mock", "live", "hybrid"]
Origin = Literal[
    "computed_from_mock", "synthetic_stub", "computed_from_live", "unavailable"
]


class DateSpan(Contract):
    """Календарные границы включительны; пояс хранится в ReportPeriods."""

    start: Date
    end: Date

    @model_validator(mode="after")
    def ordered(self):
        if self.end < self.start:
            raise ValueError("Конец периода раньше начала")
        return self


class WeekPeriod(DateSpan):
    @model_validator(mode="after")
    def full_week(self):
        if self.start.weekday() != 0 or self.end != self.start + timedelta(days=6):
            raise ValueError("Нужна полная ISO-неделя: понедельник–воскресенье")
        return self


CalendarKind = Literal["month", "half_year", "year"]


def calendar_start(day: date, kind: CalendarKind):
    span = {"month": 1, "half_year": 6, "year": 12}[kind]
    return day.replace(month=1 + (day.month - 1) // span * span, day=1)


class MonthPeriod(DateSpan):
    """Один, шесть или двенадцать календарных месяцев, включая текущий период."""

    kind: CalendarKind

    @model_validator(mode="after")
    def calendar_month(self):
        if self.start != calendar_start(self.end, self.kind):
            raise ValueError(
                "Границы должны лежать в одном календарном периоде с первого числа"
            )
        return self

    @property
    def title(self):
        return {"month": "Месяц", "half_year": "Полугодие", "year": "Год"}[self.kind]

    @property
    def previous_start(self):
        return calendar_start(self.start - timedelta(days=1), self.kind)

    @property
    def partial(self):
        return calendar_start(self.end + timedelta(days=1), self.kind) == self.start

    def comparable(self, start: date) -> "MonthPeriod":
        final = start.replace(month=start.month + self.end.month - self.start.month)
        last = monthrange(final.year, final.month)[1]
        return MonthPeriod(
            kind=self.kind,
            start=start,
            end=final.replace(day=min(self.end.day, last) if self.partial else last),
        )


ReportPeriod = WeekPeriod | MonthPeriod


class OwnerReportRequest(Contract):
    """Запрос без прав доступа: владельца и источники определяет runtime."""

    week_start: Date = Field(description="Понедельник завершённой недели YYYY-MM-DD")
    include_yoy: StrictBool = True
    template_version: Literal[LAYOUT_VERSION] = LAYOUT_VERSION
    # Поле прежнего формата сохранено для чтения архивов и проверки ключа версии.
    demo_scenario: DemoScenario = DemoScenario.FULL

    @model_validator(mode="after")
    def monday(self):
        if self.week_start.weekday() != 0:
            raise ValueError("week_start должен быть понедельником")
        return self


class MonthlyOwnerReportRequest(Contract):
    """Запрос календарного месяца с явной датой последнего учтённого дня."""

    kind: CalendarKind = "month"
    month_start: Date
    through: Date
    include_yoy: StrictBool = True
    template_version: Literal[LAYOUT_VERSION] = LAYOUT_VERSION

    @model_validator(mode="after")
    def same_month(self):
        MonthPeriod(kind=self.kind, start=self.month_start, end=self.through)
        return self


class ReportPeriods(Contract):
    current: ReportPeriod
    previous: ReportPeriod
    year_ago: ReportPeriod | None = None
    year_ago_reason: Text | None = None
    timezone: Literal[TIMEZONE] = TIMEZONE
    boundaries: Literal["inclusive"] = "inclusive"

    @property
    def distinct_periods(self):
        """При годовом отчёте сравнения имеют одну общую базу."""
        return (self.current, self.previous) + (
            (self.year_ago,) if self.year_ago and self.year_ago != self.previous else ()
        )

    @model_validator(mode="after")
    def consistent(self):
        if isinstance(self.current, MonthPeriod):
            last_month = self.current.previous_start
            if self.previous != self.current.comparable(last_month):
                raise ValueError("Несопоставимый предыдущий месяц")
            if self.year_ago is None:
                if not self.year_ago_reason:
                    raise ValueError("Отсутствие годовой пары требует причины")
            elif self.year_ago_reason or self.year_ago != self.current.comparable(
                self.current.start.replace(year=self.current.start.year - 1)
            ):
                raise ValueError("Несопоставимый месяц прошлого года")
            return self
        if any(isinstance(p, MonthPeriod) for p in (self.previous, self.year_ago)):
            raise ValueError("ISO-неделя сравнивается только с неделей")
        if self.previous.start != self.current.start - timedelta(days=7):
            raise ValueError("previous должна быть предыдущей неделей")
        if self.year_ago is None:
            if not self.year_ago_reason:
                raise ValueError("Отсутствие годовой пары требует причины")
        else:
            year, week, _ = self.current.start.isocalendar()
            if self.year_ago.start.isocalendar()[:2] != (year - 1, week):
                raise ValueError("YoY требует ту же ISO-неделю предыдущего ISO-года")
            if self.year_ago_reason:
                raise ValueError("У существующей годовой пары нет причины отсутствия")
        return self


class SourceBinding(Contract):
    """Явная привязка адаптера к кабинету/базе, без секрета и динамического импорта."""

    key: ID
    provider: ID
    scope_id: ID
    mode: Mode
    domain: ChannelId | Literal["production"] | None = None


class ReportContext(Contract):
    owner_id: ID
    request: OwnerReportRequest | MonthlyOwnerReportRequest
    periods: ReportPeriods
    mode: ReportMode
    policy: ReportPolicy
    bindings: tuple[SourceBinding, ...] = Field(default=(), max_length=MAX_SOURCES)
    methodology_version: ID
    schema_version: Literal[SCHEMA_VERSION] = SCHEMA_VERSION
    layout_version: Literal[LAYOUT_VERSION] = LAYOUT_VERSION
    analysis_policy_version: ID = ANALYSIS_POLICY_VERSION
    timeout_seconds: StrictInt = Field(default=120, ge=1, le=3600)
    max_source_rows: StrictInt = Field(default=10000, ge=1, le=1000000)

    @model_validator(mode="after")
    def consistent(self):
        monthly = isinstance(self.request, MonthlyOwnerReportRequest)
        if monthly and (
            self.mode != "hybrid"
            or self.periods.current
            != MonthPeriod(
                kind=self.request.kind,
                start=self.request.month_start,
                end=self.request.through,
            )
        ):
            raise ValueError("Месячный запрос требует рабочий отчёт за тот же период")
        if not monthly and (
            not isinstance(self.periods.current, WeekPeriod)
            or self.request.week_start != self.periods.current.start
        ):
            raise ValueError("Запрос и периоды расходятся")
        if not self.request.include_yoy and self.periods.year_ago:
            raise ValueError("Годовая пара не запрошена")
        if (
            self.request.include_yoy
            and not self.periods.year_ago
            and not (monthly and self.request.kind == "year")
        ):
            if monthly:
                raise ValueError("Запрошенная годовая пара существует")
            year, week, _ = self.periods.current.start.isocalendar()
            try:
                date.fromisocalendar(year - 1, week, 1)
            except ValueError:
                pass
            else:
                raise ValueError("Запрошенная годовая пара существует")
        if self.policy.demo_only and self.mode != "mock":
            raise ValueError("Demo-политика запрещена в live")
        if self.policy.effective_from > self.periods.current.start or (
            self.policy.effective_to
            and self.policy.effective_to < self.periods.current.end
        ):
            raise ValueError("Политика не покрывает текущую неделю")
        require_unique([b.key for b in self.bindings], "bindings")
        if self.mode != "hybrid" and any(b.mode != self.mode for b in self.bindings):
            raise ValueError("Нельзя смешивать режимы источников")
        return self


class SourceRef(Contract):
    id: ID
    binding_key: ID
    owner_id: ID
    scope_id: ID
    mode: Mode
    origin: Origin
    snapshot_id: ID | None = None
    kind: Literal["transactional", "reference"] = "transactional"
    period: DateSpan | None = Field(
        default=None, description="None допустим для справочного входа"
    )
    retrieved_at: AwareDatetime
    adapter_version: ID
    methodology_version: ID
    data_status: DataStatus
    limitations: tuple[Text, ...] = Field(default=(), max_length=30)

    @model_validator(mode="after")
    def consistent(self):
        if self.data_status != "complete" and not self.limitations:
            raise ValueError("Неполный источник требует объяснения")
        if (self.origin == "unavailable") != (self.data_status == "unavailable"):
            raise ValueError("Происхождение unavailable должно соответствовать полноте")
        if self.mode == "live" and self.origin not in (
            "computed_from_live",
            "unavailable",
        ):
            raise ValueError("Синтетика запрещена в live")
        if self.mode == "mock" and self.origin == "computed_from_live":
            raise ValueError("Live-происхождение запрещено в mock")
        if self.data_status != "unavailable" and not self.snapshot_id:
            raise ValueError("Доступные данные требуют snapshot/run ID")
        if (
            self.data_status != "unavailable"
            and self.kind == "transactional"
            and self.period is None
        ):
            raise ValueError("Операционный источник требует явного периода")
        return self


class ProviderResult[T: Contract](Contract):
    """Нормализованный вход; частичный payload допустим с ограничениями SourceRef."""

    source: SourceRef
    data: T | None = None

    @model_validator(mode="after")
    def consistent(self):
        if (self.data is None) != (self.source.data_status == "unavailable"):
            raise ValueError("Данные и доступность источника расходятся")
        return self


class DimensionRef(Contract):
    kind: Literal["store", "product", "buyer", "area", "coverage"]
    id: ID
    label: Text


class ReportMetric(Contract):
    """Число одного периода/разреза. Частичный итог хранится отдельной метрикой покрытия.

    definition_id — семантический ключ каталога, не доказательство совместимости
    методик. Для неизвестного значения value=None и reason обязательны; 0 — число.
    """

    id: ID
    definition_id: ID
    value: Exact | None = None
    unit: Unit
    currency: Currency | None = None
    period: ReportPeriod
    methodology_version: ID
    channel: ChannelId | None = None
    dimension: DimensionRef | None = None
    data_status: DataStatus
    reason: Text | None = None
    source_refs: tuple[ID, ...] = Field(default=(), max_length=MAX_SOURCES)

    @model_validator(mode="after")
    def consistent(self):
        spec = METRIC_SPECS.get(self.definition_id)
        if spec is None or spec[1] != self.unit:
            raise ValueError("Неизвестная метрика или несовместимая единица")
        if self.unit not in MONETARY_UNITS and self.currency is not None:
            raise ValueError("Валюта допустима только для денежных единиц")
        if self.data_status == "complete":
            if self.value is None or not self.source_refs:
                raise ValueError("Полное значение требует числа и источников")
            if self.unit in MONETARY_UNITS and self.currency is None:
                raise ValueError("Денежное значение требует валюты")
        elif self.value is not None or not self.reason:
            raise ValueError("Неизвестное значение — null с причиной, а не число")
        require_unique(self.source_refs, "metric.source_refs")
        return self


class MetricRef(Contract):
    metric_id: ID


class MetricChange(Contract):
    """Разница в единицах ряда; процент к модулю базы, null при нулевой базе."""

    current_id: ID
    reference_id: ID
    absolute: Exact | None = None
    percent: Exact | None = None
    reason: Text | None = None

    @model_validator(mode="after")
    def consistent(self):
        if self.absolute is None and (self.percent is not None or not self.reason):
            raise ValueError("Неизвестное изменение требует причины и null процентов")
        if self.percent is None and not self.reason:
            raise ValueError("Отсутствие процента требует причины")
        return self


class MetricSeries(Contract):
    """Сопоставимые значения; разницы/проценты вычислит сборщик, не валидатор DTO."""

    current: ReportMetric
    previous: ReportMetric | None = None
    year_ago: ReportMetric | None = None
    previous_change: MetricChange | None = None
    year_ago_change: MetricChange | None = None

    @model_validator(mode="after")
    def compatible(self):
        for change, reference in (
            (self.previous_change, self.previous),
            (self.year_ago_change, self.year_ago),
        ):
            if change and (
                reference is None
                or (change.current_id, change.reference_id)
                != (self.current.id, reference.id)
            ):
                raise ValueError("Изменение ссылается вне своего ряда")
        require_unique(
            [m.id for m in (self.current, self.previous, self.year_ago) if m],
            "series.metrics",
        )
        if isinstance(self.current.period, MonthPeriod):
            current = self.current.period
            previous_start = current.previous_start
            if self.previous and self.previous.period != current.comparable(
                previous_start
            ):
                raise ValueError(
                    "Предыдущая точка должна относиться к сопоставимому месяцу"
                )
            if self.year_ago and self.year_ago.period != current.comparable(
                current.start.replace(year=current.start.year - 1)
            ):
                raise ValueError(
                    "Годовая точка должна относиться к сопоставимому месяцу прошлого года"
                )
        elif self.previous and (
            not isinstance(self.previous.period, WeekPeriod)
            or self.previous.period.start
            != self.current.period.start - timedelta(days=7)
        ):
            raise ValueError("Предыдущая точка должна относиться к предыдущей неделе")
        if self.year_ago and isinstance(self.current.period, WeekPeriod):
            year, week, _ = self.current.period.start.isocalendar()
            if not isinstance(
                self.year_ago.period, WeekPeriod
            ) or self.year_ago.period.start.isocalendar()[:2] != (year - 1, week):
                raise ValueError(
                    "Годовая точка должна относиться к той же ISO-неделе прошлого года"
                )
        for other in (self.previous, self.year_ago):
            if other is None:
                continue
            for field in (
                "definition_id",
                "unit",
                "currency",
                "channel",
                "dimension",
                "methodology_version",
            ):
                if getattr(other, field) != getattr(self.current, field):
                    raise ValueError(f"Несопоставимый ряд: {field}")
        return self


class ReportFact(Contract):
    """Наблюдение с проверенными ссылками; числовую подпись строит код по метрикам."""

    id: ID
    kind: Literal["observation", "limitation"]
    title: Text
    metrics: tuple[MetricRef, ...] = Field(default=(), max_length=20)
    source_refs: tuple[ID, ...] = Field(default=(), max_length=MAX_SOURCES)


class InsightSelection(Contract):
    """Порядок выбранных готовых фактов; свободного текста/новых чисел здесь нет."""

    fact_ids: tuple[ID, ...] = Field(default=(), max_length=10)

    @model_validator(mode="after")
    def unique(self):
        require_unique(self.fact_ids, "insights")
        return self


class MetricGroup(Contract):
    series: tuple[MetricSeries, ...] = Field(default=(), max_length=MAX_SERIES)


class ChannelRow(MetricGroup):
    channel: ChannelId

    @model_validator(mode="after")
    def consistent(self):
        if any(s.current.channel != self.channel for s in self.series):
            raise ValueError("Метрика другого канала в строке")
        currencies = {s.current.currency for s in self.series if s.current.currency}
        if len(currencies) > 1:
            raise ValueError("Нельзя смешивать валюты в строке канала")
        return self


class EntityRow(MetricGroup):
    entity: DimensionRef

    @model_validator(mode="after")
    def consistent(self):
        if any(s.current.dimension != self.entity for s in self.series):
            raise ValueError("Метрика другого разреза в строке")
        return self


class SummaryPayload(MetricGroup):
    kind: Literal["summary"] = "summary"
    stock_at: Date | None = None
    stock_items: tuple[EntityRow, ...] = Field(default=(), max_length=MAX_ROWS)
    total_channels: tuple[ChannelId, ...] = ()
    missing_revenue_channels: tuple[ChannelId, ...] = ()
    comparable_channels: tuple[ChannelId, ...] = ()
    previous_channels: tuple[ChannelId, ...] = ()
    year_ago_channels: tuple[ChannelId, ...] = ()
    comparable_previous: tuple[MetricSeries, ...] = Field(
        default=(), max_length=MAX_SERIES
    )
    comparable_year_ago: tuple[MetricSeries, ...] = Field(
        default=(), max_length=MAX_SERIES
    )

    @model_validator(mode="after")
    def stock_consistent(self):
        require_unique(self.total_channels, "total_channels")
        require_unique(self.missing_revenue_channels, "missing_revenue_channels")
        if set(self.total_channels) & set(self.missing_revenue_channels):
            raise ValueError(
                "Канал выручки не может быть одновременно включён и пропущен"
            )
        require_unique([row.entity.id for row in self.stock_items], "stock_items")
        if bool(self.stock_items) != (self.stock_at is not None) or any(
            row.entity.kind != "product"
            or any(
                series.current.definition_id != "physical_stock"
                for series in row.series
            )
            for row in self.stock_items
        ):
            raise ValueError("Остатки требуют даты и товарного разреза")
        return self


class CostGap(Contract):
    sku: ID
    label: Text
    revenue: Exact
    reason: Text | None = None


class ChannelCostAudit(Contract):
    channel: ChannelId
    known_revenue: Exact
    uncovered_count: StrictInt = Field(ge=0)
    gaps: tuple[CostGap, ...] = Field(default=(), max_length=MAX_ROWS)
    reason: Text | None = None


class ChannelEconomicsPayload(Contract):
    kind: Literal["channel_economics"] = "channel_economics"
    rows: tuple[ChannelRow, ...] = Field(default=(), max_length=len(ChannelId))
    cost_audit: tuple[ChannelCostAudit, ...] = Field(
        default=(), max_length=len(ChannelId)
    )

    @model_validator(mode="after")
    def unique_rows(self):
        require_unique([r.channel for r in self.rows], "channels")
        require_unique([r.channel for r in self.cost_audit], "cost_audit")
        return self


class RetailPayload(MetricGroup):
    kind: Literal["retail"] = "retail"
    stores: tuple[EntityRow, ...] = Field(default=(), max_length=MAX_ROWS)
    comparable_store_ids: tuple[ID, ...] = Field(default=(), max_length=MAX_ROWS)
    comparable_previous_ids: tuple[ID, ...] = Field(default=(), max_length=MAX_ROWS)
    comparable_previous: tuple[MetricSeries, ...] = Field(
        default=(), max_length=MAX_SERIES
    )
    comparable_year_ago: tuple[MetricSeries, ...] = Field(
        default=(), max_length=MAX_SERIES
    )

    @model_validator(mode="after")
    def stores_valid(self):
        require_unique([r.entity.id for r in self.stores], "stores")
        require_unique(self.comparable_store_ids, "comparable_stores")
        require_unique(self.comparable_previous_ids, "comparable_previous_stores")
        if any(r.entity.kind != "store" for r in self.stores):
            raise ValueError("Розница ожидает разрез store")
        if not {*self.comparable_store_ids, *self.comparable_previous_ids} <= {
            r.entity.id for r in self.stores
        }:
            raise ValueError("Сопоставимый магазин отсутствует в разделе")
        return self


class MarketplacesPayload(ChannelEconomicsPayload):
    kind: Literal["marketplaces"] = "marketplaces"
    expense_series: tuple[MetricSeries, ...] = Field(default=(), max_length=MAX_ROWS)

    @model_validator(mode="after")
    def channels(self):
        archive_channels = MARKETPLACE_CHANNELS | {ChannelId.LAMODA}
        if any(r.channel not in archive_channels for r in self.rows):
            raise ValueError("Ожидается канал маркетплейса")
        if any(
            s.current.channel not in archive_channels
            or not s.current.definition_id.startswith("expense_")
            for s in self.expense_series
        ):
            raise ValueError(
                "Расходы требуют канал маркетплейса и определение expense_*"
            )
        return self


class CommercialChannelsPayload(ChannelEconomicsPayload):
    kind: Literal["commercial_channels"] = "commercial_channels"

    @model_validator(mode="after")
    def channels(self):
        if any(r.channel not in COMMERCIAL_CHANNELS for r in self.rows):
            raise ValueError("Ожидается ИМ, опт или ЗЯ")
        return self


class ProductionProductsPayload(MetricGroup):
    kind: Literal["production_products"] = "production_products"
    areas: tuple[EntityRow, ...] = Field(default=(), max_length=MAX_ROWS)
    retail_online_top: tuple[EntityRow, ...] = Field(
        default=(), max_length=TOP_PRODUCTS
    )
    sku_mapping_version: ID | None = None

    @model_validator(mode="after")
    def mapping(self):
        require_unique([r.entity.id for r in self.areas], "areas")
        require_unique([r.entity.id for r in self.retail_online_top], "products")
        if any(r.entity.kind != "area" for r in self.areas) or any(
            r.entity.kind != "product" for r in self.retail_online_top
        ):
            raise ValueError("Неверный разрез участка/товара")
        if self.retail_online_top and not self.sku_mapping_version:
            raise ValueError("Общий топ требует версии явной SKU-карты")
        return self


class MethodologyPayload(Contract):
    kind: Literal["methodology"] = "methodology"
    definition_ids: tuple[ID, ...] = Field(default=(), max_length=MAX_FACTS)
    exclusions: tuple[Text, ...] = Field(default=(), max_length=30)


SectionPayload = Annotated[
    SummaryPayload
    | ChannelEconomicsPayload
    | RetailPayload
    | MarketplacesPayload
    | CommercialChannelsPayload
    | ProductionProductsPayload
    | MethodologyPayload,
    Field(discriminator="kind"),
]


class SectionResult(Contract):
    id: SectionId
    title: Text
    status: RunStatus = "pending"
    data_status: DataStatus = "unavailable"
    payload: SectionPayload
    facts: tuple[ReportFact, ...] = Field(default=(), max_length=MAX_FACTS)
    source_refs: tuple[ID, ...] = Field(default=(), max_length=MAX_SOURCES)
    limitations: tuple[Text, ...] = Field(default=(), max_length=30)

    @model_validator(mode="after")
    def consistent(self):
        if self.id != self.payload.kind:
            raise ValueError("ID раздела не соответствует payload")
        if self.data_status != "complete" and not self.limitations:
            raise ValueError("Неполный раздел требует причины")
        if self.data_status == "complete" and self.id != SectionId.METHODOLOGY:
            if not any(
                s.current.data_status == "complete" for s in self.metric_series()
            ):
                raise ValueError(
                    "Полный аналитический раздел требует известных показателей"
                )
        require_unique(self.source_refs, "section.source_refs")
        return self

    def metric_series(self) -> tuple[MetricSeries, ...]:
        """Вернуть все ряды payload для проверки ссылок, без расчёта или загрузки данных."""
        payload = self.payload
        result = list(payload.series) if isinstance(payload, MetricGroup) else []
        if isinstance(payload, (SummaryPayload, RetailPayload)):
            result.extend((*payload.comparable_previous, *payload.comparable_year_ago))
        if isinstance(payload, MarketplacesPayload):
            result.extend(payload.expense_series)
        rows = ()
        if isinstance(payload, SummaryPayload):
            rows = payload.stock_items
        elif isinstance(payload, ChannelEconomicsPayload):
            rows = payload.rows
        elif isinstance(payload, RetailPayload):
            rows = payload.stores
        elif isinstance(payload, ProductionProductsPayload):
            rows = (*payload.areas, *payload.retail_online_top)
        for row in rows:
            result.extend(row.series)
        return tuple(result)


class OwnerReport(Contract):
    revenue_trend: dict[ChannelId, dict[Date, Exact]] = Field(default_factory=dict)
    id: ID
    revision: StrictInt = Field(default=1, ge=1)
    parent_id: ID | None = None
    created_at: AwareDatetime
    context: ReportContext
    status: RunStatus = "pending"
    data_status: DataStatus = "unavailable"
    business_verified: Literal[False] = False
    sources: tuple[SourceRef, ...] = Field(default=(), max_length=MAX_SOURCES)
    sections: tuple[SectionResult, ...] = Field(
        min_length=len(SECTION_ORDER), max_length=len(SECTION_ORDER)
    )
    insights: InsightSelection = Field(default_factory=InsightSelection)

    @model_validator(mode="after")
    def references(self):
        if tuple(s.id for s in self.sections) != SECTION_ORDER:
            raise ValueError("Нужны семь уникальных разделов в порядке шаблона")
        if (self.revision == 1) != (
            self.parent_id is None
        ) or self.parent_id == self.id:
            raise ValueError("Ревизия/родитель некорректны")
        if self.status == "ready" and any(s.status != "ready" for s in self.sections):
            raise ValueError("Готовый отчёт требует завершённых разделов")
        statuses = {s.data_status for s in self.sections}
        expected = (
            "complete"
            if statuses == {"complete"}
            else "unavailable"
            if statuses == {"unavailable"}
            else "partial"
        )
        if self.data_status != expected:
            raise ValueError("Полнота отчёта не соответствует разделам")
        require_unique([s.id for s in self.sources], "sources")
        sources = {s.id: s for s in self.sources}
        bindings = {b.key: b for b in self.context.bindings}
        for source in self.sources:
            binding = bindings.get(source.binding_key)
            if binding is None or (source.owner_id, source.scope_id, source.mode) != (
                self.context.owner_id,
                binding.scope_id,
                binding.mode,
            ):
                raise ValueError("Источник вне scope/режима отчёта")
        metrics = []
        facts = []
        for section in self.sections:
            if not set(section.source_refs) <= sources.keys():
                raise ValueError("Неизвестный источник раздела")
            facts.extend(section.facts)
            for series in section.metric_series():
                for metric, period in (
                    (series.current, self.context.periods.current),
                    (series.previous, self.context.periods.previous),
                    (series.year_ago, self.context.periods.year_ago),
                ):
                    if metric is None:
                        continue
                    if metric.period != period:
                        raise ValueError("Метрика другого периода")
                    metrics.append(metric)
                    if not set(metric.source_refs) <= set(section.source_refs):
                        raise ValueError("Метрика ссылается вне источников раздела")
                    for ref in metric.source_refs:
                        source = sources[ref]
                        if (
                            metric.data_status == "complete"
                            and source.data_status != "complete"
                        ):
                            raise ValueError(
                                "Неполный источник не подтверждает полную метрику"
                            )
                        if source.period and (
                            source.period.start > metric.period.start
                            or source.period.end < metric.period.end
                        ):
                            raise ValueError("Источник не покрывает период метрики")
        require_unique([m.id for m in metrics], "metrics")
        require_unique([f.id for f in facts], "facts")
        if len(facts) > MAX_FACTS:
            raise ValueError("Превышен общий лимит фактов")
        metric_ids = {m.id for m in metrics}
        for fact in facts:
            require_unique([r.metric_id for r in fact.metrics], "fact.metrics")
            require_unique(fact.source_refs, "fact.source_refs")
            if (
                not {r.metric_id for r in fact.metrics} <= metric_ids
                or not set(fact.source_refs) <= sources.keys()
            ):
                raise ValueError("Неизвестная ссылка факта")
            if fact.kind == "observation" and not fact.metrics:
                raise ValueError("Наблюдение требует ссылок на метрики")
        if not set(self.insights.fact_ids) <= {f.id for f in facts}:
            raise ValueError("Резюме выбирает неизвестный факт")
        return self


class ReportRunRef(Contract):
    """Компактный ответ для чата/UI; не содержит таблиц и исходных выгрузок."""

    id: ID
    revision: StrictInt = Field(ge=1)
    status: RunStatus
    data_status: DataStatus
    mode: ReportMode
    period: ReportPeriod
