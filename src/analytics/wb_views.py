"""Ограниченные контракты аналитических инструментов, без исходных выгрузок."""

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from src.analytics.contracts import AnalysisPeriod
from src.analytics.wb_methodology import MetricDefinition
from src.analytics.wb_weekly import (
    MetricChange,
    MetricValue,
    SourceReference,
    WeeklySummaryResult,
)

RunId = Annotated[
    str,
    Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"),
]


class WBMetricLookup(BaseModel):
    """Определение показателя без чисел кабинета; неизвестный ID не роняет чат."""

    status: Literal["defined", "not_found"]
    definition: MetricDefinition | None
    available_ids: list[str] = Field(default_factory=list)


class WBRunIds(BaseModel):
    """ID исходных запусков из предыдущего результата; не ID отчётов площадки."""

    model_config = ConfigDict(extra="forbid")
    orders: RunId | None = Field(
        default=None,
        description="run_id оперативных заказов; None означает недоступный источник.",
    )
    sales: RunId | None = Field(
        default=None, description="run_id оперативных продаж/возвратов."
    )
    finance: RunId | None = Field(
        default=None, description="run_id недельной финансовой детализации."
    )


class WBRunSelection(BaseModel):
    """Повторное чтение тех же снимков без сети; права и покрытие проверяет сервис."""

    model_config = ConfigDict(extra="forbid")
    current: WBRunIds = Field(
        description="Источники текущей недели; берутся из sources.current результата сводки."
    )
    previous: WBRunIds | None = Field(
        default=None,
        description="Источники предыдущей недели; могут совпадать с current для общей двухнедельной загрузки.",
    )
    year_ago: WBRunIds | None = Field(
        default=None,
        description="Источники той же ISO-недели прошлого года, если они уже получены.",
    )


class MetricPoint(BaseModel):
    value: int | Decimal | None
    status: Literal["available", "partial", "unavailable", "undefined"]
    reason: str | None = None


class MetricSeries(BaseModel):
    id: str
    title: str
    unit: str
    currency: str | None = None
    current: MetricPoint
    previous: MetricPoint | None = None
    wow: MetricChange | None = None
    year_ago: MetricPoint | None = None
    yoy: MetricChange | None = None


class ExpenseLine(BaseModel):
    currency: str
    document: str
    operation: str
    metric: MetricValue


class WBAnalyticView(BaseModel):
    """Общие признаки происхождения и ограничения ответа инструмента."""

    calculation_id: str
    calculated_at: AwareDatetime
    source: str = "WB API"
    mode: Literal["mock", "live"]
    account_id: str
    methodology_version: str
    timezone: str = "Europe/Moscow"
    period: AnalysisPeriod
    status: Literal["complete", "partial", "unavailable"]
    sources: WBRunSelection
    source_details: list[SourceReference]
    warnings: list[str]
    warnings_truncated: bool = False


class WBSummaryView(WBAnalyticView):
    """Компактная сводка; нет сырых строк, максимум 3 валюты и 10 расходов."""

    previous_period: AnalysisPeriod | None
    year_ago_period: AnalysisPeriod | None
    wow_status: str
    yoy_status: str
    yoy_reason: str | None = None
    metrics: list[MetricSeries]
    expense_examples: list[ExpenseLine]
    expenses_truncated: bool
    currencies_truncated: bool
    unavailable_metrics: list[MetricValue]


class ProductEntry(BaseModel):
    nm_id: int
    label: str
    ordered_units: MetricPoint
    net_realized_units: MetricPoint
    revenue_before_spp: MetricPoint
    average_realized_price: MetricPoint
    previous_revenue: MetricPoint | None
    revenue_change: MetricChange | None


class WBProductView(WBAnalyticView):
    currency: str | None
    available_currencies: list[str]
    ranking_complete: bool = Field(
        description="Полнота рейтинга среди наблюдаемых финансовых товаров выбранной валюты, не всего каталога."
    )
    ranking_reason: str | None = None
    products: list[ProductEntry]
    total_products_observed: int = Field(
        description="Число учтённых кандидатов после фильтров nmId/валюты; при внутреннем лимите — нижняя оценка."
    )
    products_truncated: bool
    unallocated_financial_rows: int
    unallocated_expense_examples: list[ExpenseLine]
    unallocated_expenses_truncated: bool


def point(value: MetricValue) -> MetricPoint:
    """Убрать повторяющиеся подписи, сохранив значение, полноту и причину null."""
    return MetricPoint(value=value.value, status=value.status, reason=value.reason)


def selection_from_result(result: WeeklySummaryResult) -> WBRunSelection:
    """Получить повторно используемые ID без кеширования клиентов/соединений."""

    def ids(week):
        return WBRunIds(**{r.kind: r.run_id for r in week.sources}) if week else None

    return WBRunSelection(
        current=ids(result.current),
        previous=ids(result.previous),
        year_ago=ids(result.year_ago),
    )


def source_details(*weeks) -> list[SourceReference]:
    """Сохранить происхождение без повторов общих двухнедельных запусков."""
    return list(
        {(s.kind, s.run_id): s for week in weeks if week for s in week.sources}.values()
    )


def bounded_warnings(warnings: list[str]) -> tuple[list[str], bool]:
    """Ограничить предупреждения 12 записями, явно отметить усечение."""
    unique = list(dict.fromkeys(warnings))
    return unique[:12], len(unique) > 12


def expense_examples(groups: dict, limit: int = 10) -> tuple[list[ExpenseLine], bool]:
    """Вернуть ограниченные ненулевые/неполные диагностические суммы, не P&L."""
    import json

    rows = []
    count = 0
    for currency, operations in sorted(groups.items()):
        for group, metrics in sorted(operations.items()):
            document, operation = json.loads(group)
            for value in metrics.values():
                if value.value == 0 and value.status == "available":
                    continue
                count += 1
                if len(rows) < limit:
                    rows.append(
                        ExpenseLine(
                            currency=currency,
                            document=document,
                            operation=operation,
                            metric=value,
                        )
                    )
    return rows, count > limit


def summary_view(result: WeeklySummaryResult) -> WBSummaryView:
    """Спроецировать рассчитанную сводку без новых вычислений и сетевых вызовов.

    Args:
        result: Результат WBWeeklySummaryService; изменения уже посчитаны Decimal.

    Returns:
        Не более 25 рядов основных метрик (7 оперативных и 6 на валюту),
        максимум 3 финансовые валюты, 10 примеров расходов и 12 предупреждений.
        Флаги усечения не позволяют выдать представление за весь набор данных.
    """
    current, previous, old = result.current, result.previous, result.year_ago
    metrics = []

    def append(value, prior, year, key):
        metrics.append(
            MetricSeries(
                id=value.id,
                title=value.title,
                unit=value.unit,
                currency=value.currency,
                current=point(value),
                previous=point(prior) if prior else None,
                wow=result.wow.changes.get(key),
                year_ago=point(year) if year else None,
                yoy=result.yoy.changes.get(key),
            )
        )

    for name, value in current.operational.items():
        append(
            value,
            previous.operational.get(name) if previous else None,
            old.operational.get(name) if old else None,
            name,
        )
    currencies = sorted(current.finance)[:3]
    for currency in currencies:
        for name, value in current.finance[currency].items():
            append(
                value,
                previous.finance.get(currency, {}).get(name) if previous else None,
                old.finance.get(currency, {}).get(name) if old else None,
                f"finance/{currency}/{name}",
            )
    expenses, truncated = expense_examples(current.expense_groups)
    warnings, warnings_truncated = bounded_warnings(
        (
            ["Демонстрационные синтетические данные, не показатели кабинета."]
            if current.mode == "mock"
            else []
        )
        + result.limitations
        + current.warnings
        + (previous.warnings if previous else [])
        + (old.warnings if old else [])
    )
    return WBSummaryView(
        calculation_id=result.calculation_id,
        calculated_at=result.calculated_at,
        mode=current.mode,
        account_id=current.account_id,
        methodology_version=result.methodology_version,
        period=current.period,
        status=current.status,
        sources=selection_from_result(result),
        source_details=source_details(current, previous, old),
        warnings=warnings,
        warnings_truncated=warnings_truncated,
        previous_period=previous.period if previous else None,
        year_ago_period=old.period if old else None,
        wow_status=result.wow.status,
        yoy_status=result.yoy.status,
        yoy_reason=result.yoy.reason,
        metrics=metrics,
        expense_examples=expenses,
        expenses_truncated=truncated,
        currencies_truncated=len(current.finance) > 3,
        unavailable_metrics=list(current.unavailable_metrics.values()),
    )
