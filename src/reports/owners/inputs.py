"""Нормализованные входы providers; это данные для сборщиков, не готовые разделы UI."""

from typing import Literal

from pydantic import Field, model_validator

from src.integrations.marketplaces.models import NativeAnalytics
from src.integrations.marketplaces.ozon_models import OzonFinanceSnapshot
from src.reports.owners.base import ID, Contract, Currency, Exact, Text, require_unique
from src.reports.owners.constants import (
    MAX_ROWS,
    MAX_SERIES,
    METRIC_SPECS,
    MONETARY_UNITS,
    ChannelId,
    Unit,
)
from src.reports.owners.models import (
    DataStatus,
    DimensionRef,
    ProviderResult,
    ReportContext,
    WeekPeriod,
)

Domain = ChannelId | Literal["production"]
PeriodRole = Literal["current", "previous", "year_ago"]


class InputMetric(Contract):
    """Точное значение с семантическим определением; native_key сохраняет имя исходной метрики."""

    key: ID
    native_key: ID
    semantic_id: ID
    unit: Unit
    currency: Currency | None = None
    value: Exact | None = None
    status: Literal["available", "partial", "unavailable", "undefined"]
    reason: Text | None = None

    @model_validator(mode="after")
    def consistent(self):
        if self.key not in METRIC_SPECS or METRIC_SPECS[self.key][1] != self.unit:
            raise ValueError("Метрика/единица отсутствует в каталоге")
        if (self.unit in MONETARY_UNITS) != (self.currency is not None):
            raise ValueError("Валюта нужна только денежной метрике")
        if (self.value is not None) != (self.status == "available"):
            raise ValueError("Число допустимо только для available")
        if self.status != "available" and not self.reason:
            raise ValueError("Неизвестное значение требует причины")
        return self


class EventLink(Contract):
    native_id: ID
    canonical_id: ID


class EconomicCoverage(Contract):
    """Явное утверждение demo-fixture о событиях, не доказательство для рабочего API."""

    version: ID
    basis: Literal["declared_demo_fixture"] = "declared_demo_fixture"
    events: tuple[EventLink, ...] = Field(max_length=10000)

    @model_validator(mode="after")
    def unique(self):
        require_unique([e.native_id for e in self.events], "native_events")
        require_unique([e.canonical_id for e in self.events], "canonical_events")
        return self


class EntityInput(Contract):
    entity: DimensionRef
    metrics: tuple[InputMetric, ...] = Field(max_length=MAX_SERIES)


class ProductRevenue(Contract):
    """Полная детализация goods после исключений, до топ-N; названия не служат ключами."""

    product_id: ID
    revenue: Exact
    currency: Currency


class ChannelInput(Contract):
    domain: Domain
    period: WeekPeriod
    metrics: tuple[InputMetric, ...] = Field(max_length=MAX_SERIES)
    entities: tuple[EntityInput, ...] = Field(default=(), max_length=10000)
    products: tuple[ProductRevenue, ...] = Field(default=(), max_length=10000)
    active_store_ids: tuple[ID, ...] | None = Field(default=None, max_length=MAX_ROWS)
    coverage: EconomicCoverage | None = None
    upstream_ids: tuple[ID, ...] = Field(default=(), max_length=100)
    native_event_ids: tuple[ID, ...] = Field(default=(), max_length=10000)
    expenses: tuple["ExpenseInput", ...] = Field(default=(), max_length=1000)
    operational_input: NativeAnalytics | None = None
    financial_input: OzonFinanceSnapshot | None = None

    @model_validator(mode="after")
    def unique(self):
        require_unique([m.key for m in self.metrics], "input.metrics")
        require_unique(
            [(e.entity.kind, e.entity.id) for e in self.entities], "input.entities"
        )
        require_unique([p.product_id for p in self.products], "input.products")
        require_unique(self.native_event_ids, "input.native_events")
        if self.coverage and {e.native_id for e in self.coverage.events} != set(
            self.native_event_ids
        ):
            raise ValueError("Карта покрытия не соответствует исходным событиям")
        if self.domain == "production" and self.coverage is not None:
            raise ValueError("Выпуск не входит в покрытие выручки")
        return self


class ExpenseInput(Contract):
    """Исходная диагностическая сумма операции; не полные расходы/P&L."""

    group: Text
    kind: Literal[
        "logistics",
        "storage",
        "acceptance",
        "penalties",
        "deductions",
        "remuneration_adjustment",
        "sales_commission",
        "acquiring",
    ]
    currency: Currency
    value: Exact | None = None
    status: Literal["available", "partial", "unavailable", "undefined"]
    reason: Text | None = None

    @model_validator(mode="after")
    def available(self):
        if (self.value is not None) != (self.status == "available") or (
            self.value is None and not self.reason
        ):
            raise ValueError("Расход требует точного значения либо причины null")
        return self


class ChannelCost(Contract):
    domain: ChannelId
    cost: Exact = Field(ge=0)
    currency: Currency
    basis_id: ID
    economic_event_ids: tuple[ID, ...] = Field(max_length=10000)


class CostInput(Contract):
    period: WeekPeriod
    rows: tuple[ChannelCost, ...] = Field(max_length=len(ChannelId))

    @model_validator(mode="after")
    def unique(self):
        require_unique([r.domain for r in self.rows], "cost.channels")
        return self


class LaborRow(Contract):
    area_id: ID
    hours: Exact = Field(ge=0)
    hourly_rate: Exact = Field(ge=0)
    currency: Currency
    rate_basis: ID


class LaborInput(Contract):
    period: WeekPeriod
    rows: tuple[LaborRow, ...] = Field(max_length=MAX_ROWS)

    @model_validator(mode="after")
    def unique(self):
        require_unique([r.area_id for r in self.rows], "labor.areas")
        return self


class SkuLink(Contract):
    domain: Literal["retail", "online"]
    product_id: ID
    canonical_id: ID
    title: Text


class SkuMapInput(Contract):
    version: ID
    links: tuple[SkuLink, ...] = Field(max_length=10000)

    @model_validator(mode="after")
    def unique(self):
        require_unique(
            [(r.domain, r.product_id) for r in self.links], "sku.source_keys"
        )
        return self


class ComparisonChannels(Contract):
    """Явный состав отдельно для WoW и YoY; None означает незапрошенное сравнение."""

    previous: tuple[ChannelId, ...]
    year_ago: tuple[ChannelId, ...] | None = None

    @model_validator(mode="after")
    def unique(self):
        require_unique(self.previous, "comparison.previous")
        if self.year_ago is not None:
            require_unique(self.year_ago, "comparison.year_ago")
        return self


class DemoInputs(Contract):
    """Полный выбранный набор входов; не OwnerReport и не результат расчёта компании."""

    context: ReportContext
    channels: tuple[ProviderResult[ChannelInput], ...] = Field(max_length=30)
    costs: tuple[ProviderResult[CostInput], ...] = Field(max_length=3)
    labor: tuple[ProviderResult[LaborInput], ...] = Field(max_length=3)
    sku_map: ProviderResult[SkuMapInput]
    expected_channels: tuple[ChannelId, ...]
    comparable_channels: ComparisonChannels

    @model_validator(mode="after")
    def scoped(self):
        bindings = {b.key: b for b in self.context.bindings}
        results = (*self.channels, *self.costs, *self.labor, self.sku_map)
        require_unique([r.source.id for r in results], "provider.sources")
        keys = []
        for result in results:
            source = result.source
            binding = bindings.get(source.binding_key)
            if binding is None or (source.owner_id, source.scope_id, source.mode) != (
                self.context.owner_id,
                binding.scope_id,
                self.context.mode,
            ):
                raise ValueError("Provider вернул данные вне scope")
            if (
                result.data
                and hasattr(result.data, "period")
                and (
                    source.period is None
                    or (source.period.start, source.period.end)
                    != (result.data.period.start, result.data.period.end)
                )
            ):
                raise ValueError("Период данных не совпадает с SourceRef")
            if source.period and (source.period.start, source.period.end) not in {
                (p.start, p.end)
                for p in (
                    self.context.periods.current,
                    self.context.periods.previous,
                    self.context.periods.year_ago,
                )
                if p
            }:
                raise ValueError("Источник другого периода вне контекста")
        for result in self.channels:
            binding = bindings[result.source.binding_key]
            if binding.domain is None or result.source.period is None:
                raise ValueError("Канал требует явного domain и недели")
            keys.append((binding.domain, result.source.period))
            if result.data and result.data.domain != binding.domain:
                raise ValueError("Канал не соответствует привязке")
            if result.data and result.data.operational_input:
                native = result.data.operational_input
                if (
                    native.scope_id != binding.scope_id
                    or native.marketplace != binding.domain
                    or (native.window.start, native.window.end)
                    != (result.data.period.start, result.data.period.end)
                ):
                    raise ValueError("Native analytics вне scope/периода канала")
            if result.data and result.data.financial_input:
                finance = result.data.financial_input
                if (
                    binding.domain != "ozon"
                    or finance.client_id != binding.scope_id
                    or (finance.window.start, finance.window.end)
                    != (result.data.period.start, result.data.period.end)
                ):
                    raise ValueError("Native finance вне scope/периода канала")
        require_unique(keys, "provider.channel_periods")
        for label, results in (("costs", self.costs), ("labor", self.labor)):
            if any(
                r.source.period is None or r.source.kind != "transactional"
                for r in results
            ):
                raise ValueError(
                    f"{label}: нужен явный операционный период даже без данных"
                )
            require_unique(
                [r.source.period for r in results], f"provider.{label}_periods"
            )
        require_unique(self.expected_channels, "expected_channels")
        for channels in (
            self.comparable_channels.previous,
            self.comparable_channels.year_ago,
        ):
            if channels is not None and not set(channels) <= set(
                self.expected_channels
            ):
                raise ValueError("Сопоставимый состав вне выбранных каналов")
        if (self.context.periods.year_ago is None) != (
            self.comparable_channels.year_ago is None
        ):
            raise ValueError("Состав YoY должен соответствовать запрошенному периоду")
        return self
