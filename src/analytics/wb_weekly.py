"""Чистый расчёт WB-недели и сравнения: без API, модели и UI."""

import hashlib
import json
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from src.analytics.contracts import AnalysisPeriod
from src.analytics.wb_methodology import (
    exact_decimal,
    get_wb_methodology,
    get_wb_metric_definition,
    normalize_finance_contribution,
    round_wb_money,
)

MOSCOW = ZoneInfo("Europe/Moscow")
SourceKind = Literal["orders", "sales", "finance"]


class MetricValue(BaseModel):
    """Значение метрики; null с причиной не подменяется нулём."""

    model_config = ConfigDict(extra="forbid")
    id: str
    title: str
    unit: str
    value: int | Decimal | None = Field(
        description="Готовое значение; null при неполноте/неопределённости. Денежный Decimal в JSON — строка."
    )
    currency: str | None = Field(
        default=None,
        description="Валюта финансовой группы; account_statistics_currency у оперативной оценки, без FX-конвертации.",
    )
    status: Literal["available", "partial", "unavailable", "undefined"] = "available"
    reason: str | None = None
    # Неокруглённый вход сравнения; исключён из публичного JSON/контекста модели.
    exact_value: int | Decimal | None = Field(default=None, exclude=True, repr=False)


class SourceReference(BaseModel):
    """Происхождение данных одной группы показателей."""

    kind: SourceKind
    run_id: str | None
    dataset_id: str | None = None
    retrieved_at: AwareDatetime | None = Field(
        default=None,
        description="Время начала исходной загрузки, не время повторного расчёта.",
    )
    source_period: AnalysisPeriod | None = None
    source_methodology_version: str | None = None
    status: Literal["complete", "partial", "unavailable"]
    reason: str | None = None


class WeekSummary(BaseModel):
    """Один период: оперативные показатели и отдельные финансовые валюты."""

    period: AnalysisPeriod
    iso_year: int
    iso_week: int
    methodology_version: str = "wb-metrics-v1"
    account_id: str
    mode: Literal["mock", "live"]
    timezone: str = "Europe/Moscow"
    status: Literal["complete", "partial", "unavailable"]
    sources: list[SourceReference]
    operational: dict[str, MetricValue]
    finance: dict[str, dict[str, MetricValue]]
    expense_groups: dict[str, dict[str, dict[str, MetricValue]]]
    unavailable_metrics: dict[str, MetricValue]
    warnings: list[str]


class MetricChange(BaseModel):
    """Изменение только сопоставимых полных значений; процент может быть null."""

    absolute: int | Decimal | None = None
    percent: Decimal | None = None
    reason: str | None = None


class WeekComparison(BaseModel):
    reference_period: AnalysisPeriod | None
    status: Literal["available", "unavailable"]
    reason: str | None = None
    changes: dict[str, MetricChange] = Field(default_factory=dict)


class WeeklySummaryResult(BaseModel):
    """Расчётный результат с привязкой к снимкам; сохранение отчёта — WB-006."""

    calculation_id: str
    calculated_at: AwareDatetime
    methodology_version: str
    current: WeekSummary
    previous: WeekSummary | None = None
    year_ago: WeekSummary | None = None
    wow: WeekComparison
    yoy: WeekComparison
    limitations: list[str]


def iso_week_period(start: date, *, as_of: date) -> AnalysisPeriod:
    """Проверить начало закрытой ISO-недели, включая переход ISO-года.

    Args:
        start: Понедельник выбранной недели.
        as_of: Сегодня в отчётном часовом поясе; явно задаётся вызывающим кодом.

    Returns:
        Понедельник–воскресенье включительно.

    Raises:
        ValueError: Не понедельник либо неделя ещё не закончилась.
    """
    end = start + timedelta(days=6)
    if start.weekday() != 0 or end >= as_of:
        raise ValueError("Нужен понедельник завершённой ISO-недели")
    return AnalysisPeriod(start=start, end=end)


def year_ago_start(start: date) -> date | None:
    """Вернуть ту же ISO-неделю предыдущего ISO-года; без недели 53 — None."""
    year, week, _ = start.isocalendar()
    try:
        return date.fromisocalendar(year - 1, week, 1)
    except ValueError:
        return None


def _add(left: Decimal, right: Decimal) -> Decimal:
    # Суммирование без округления Decimal-контекстом даже для длинных коэффициентов.
    places = min(left.as_tuple().exponent, right.as_tuple().exponent)
    with localcontext() as context:
        context.prec = max(28, max(left.adjusted(), right.adjusted()) - places + 3)
        return left + right


def divide_decimal(left: int | Decimal, right: int | Decimal) -> Decimal:
    """Разделить точные значения с запасом точности без округления до копеек.

    Args:
        left: Числитель Decimal/целое без float.
        right: Ненулевой знаменатель; ограничения бизнес-отношения проверяет
            вызывающий расчёт (например, положительное количество).

    Returns:
        Decimal до финального округления; периодические дроби ограничены
        вычислительной точностью не менее 64 значащих цифр.
    """
    with localcontext() as context:
        context.prec = max(64, len(str(left)) + len(str(right)) + 8)
        return Decimal(left) / Decimal(right)


def metric_value(
    metric_id: str,
    value: int | Decimal | None,
    *,
    currency: str | None = None,
    status: Literal["available", "partial", "unavailable", "undefined"] = "available",
    reason: str | None = None,
) -> MetricValue:
    """Привязать значение к определению и округлить только публичный результат.

    Args:
        metric_id: Точный ID из каталога wb-metrics-v1.
        value: Рассчитанное число или None; отсутствие не превращается в 0.
        currency: Валюта денежных значений, без конвертации.
        status: Полнота конкретной метрики, независимо от соседних показателей.
        reason: Код причины для null/неполноты.

    Returns:
        Метрика с подписью/единицей из каталога; точное значение для сравнения
        сохраняется только во внутреннем exact_value и исключено из JSON.
    """
    definition = get_wb_metric_definition(metric_id)
    if value is not None:
        value = exact_decimal(value) if isinstance(value, Decimal) else value
        if type(value) is not int and not isinstance(value, Decimal):
            raise ValueError("Метрика должна использовать int/Decimal без float/bool")
    return MetricValue(
        id=metric_id,
        title=definition.title,
        unit=definition.unit,
        value=round_wb_money(value) if isinstance(value, Decimal) else value,
        exact_value=value,
        currency=currency,
        status=status,
        reason=reason,
    )


class WeekAccumulator:
    """Порционный расчёт с дедупликацией, не загружающий всю выгрузку."""

    def __init__(self, kind: SourceKind, period: AnalysisPeriod):
        self.kind, self.period = kind, period
        self.seen: dict[tuple, str] = {}
        self.counts = dict.fromkeys(
            (
                "orders_units",
                "cancelled_order_units",
                "operational_sales_units",
                "operational_return_units",
            ),
            0,
        )
        self.ordered_amount = Decimal(0)
        self.finance: dict[str, dict[str, int | Decimal]] = {}
        self.expenses: dict[str, dict[str, dict[str, Decimal]]] = {}
        self.problems: set[str] = set()
        self.metric_problems: set[str] = set()
        self.currency_problems: dict[str, set[str]] = {}
        self.read_rows = 0
        self.expense_definitions = tuple(
            m
            for m in get_wb_methodology().metrics
            if m.source == "finance"
            and m.date_field == "rrDate"
            and len(m.fields) == 2
            and m.fields[-1] == "currency"
        )

    def add(self, rows: Iterable[dict[str, Any]]) -> None:
        """Принять проверенную страницу, отобрать даты и исключить повторы.

        Args:
            rows: Строки после официальной валидации, деньги без float.

        Returns:
            None. Обновляет только агрегаты. Конфликт одинакового ключа делает
            источник неполным; неизвестные операции влияют на зависимые метрики.
        """
        for row in rows:
            self.read_rows += 1
            try:
                self._row(row)
            except (KeyError, ValueError, TypeError, ArithmeticError):
                self.problems.add("invalid_row")

    def _row(self, row: dict[str, Any]) -> None:
        if self.kind == "finance":
            key = (row["reportId"], row["rrdId"])
            day = date.fromisoformat(row["rrDate"])
        else:
            key = (row["srid"] if self.kind == "orders" else row["saleID"],)
            if not key[0]:
                raise ValueError("Пустой ключ события")
            event = datetime.fromisoformat(row["date"])
            day = (
                event.replace(tzinfo=MOSCOW)
                if event.tzinfo is None
                else event.astimezone(MOSCOW)
            ).date()
        # Состояние события важно даже при изменении его даты за границы недели.
        fingerprint = hashlib.sha256(
            json.dumps(row, sort_keys=True, default=str).encode()
        ).hexdigest()
        if key in self.seen:
            if self.seen[key] != fingerprint:
                self.problems.add("conflicting_duplicate")
            return
        self.seen[key] = fingerprint
        if not self.period.start <= day <= self.period.end:
            return
        if self.kind == "orders":
            self.counts["orders_units"] += 1
            if type(row["isCancel"]) is not bool:
                raise ValueError("Некорректный признак отмены")
            self.counts["cancelled_order_units"] += int(row["isCancel"])
            try:
                amount = exact_decimal(row["priceWithDisc"])
                if amount < 0:
                    raise ValueError("Отрицательная цена заказа")
                self.ordered_amount = _add(self.ordered_amount, amount)
            except (KeyError, ValueError):
                self.metric_problems.add("ordered_amount")
        elif self.kind == "sales":
            prefix = row["saleID"][:1]
            if prefix not in ("S", "R"):
                self.problems.add("unknown_sale_prefix")
            else:
                self.counts[
                    "operational_sales_units"
                    if prefix == "S"
                    else "operational_return_units"
                ] += 1
        else:
            self._finance(row)

    def _finance(self, row: dict[str, Any]) -> None:
        currency = row["currency"]
        if not isinstance(currency, str) or not currency.strip():
            raise ValueError("Неизвестная валюта")
        if currency not in self.finance and len(self.finance) >= 10:
            raise ValueError("Слишком много валют в снимке")
        values = self.finance.setdefault(
            currency,
            {
                "financial_sale_units": 0,
                "financial_return_units": 0,
                "net_realized_units": 0,
                "revenue_before_spp": Decimal(0),
            },
        )
        errors = self.currency_problems.setdefault(currency, set())
        contribution = normalize_finance_contribution(row)
        if contribution.net_units is None:
            errors.update(
                ("financial_sale_units", "financial_return_units", "net_realized_units")
            )
        elif contribution.net_units != 0:
            values[
                "financial_sale_units"
                if contribution.net_units > 0
                else "financial_return_units"
            ] += 1
            values["net_realized_units"] += contribution.net_units
        if contribution.revenue_before_spp is None:
            errors.add("revenue_before_spp")
        else:
            values["revenue_before_spp"] = _add(
                values["revenue_before_spp"], contribution.revenue_before_spp
            )
        group = json.dumps(
            [row["docTypeName"], row["sellerOperName"]], ensure_ascii=False
        )
        groups = self.expenses.setdefault(currency, {})
        if group not in groups and len(groups) >= 50:
            self.problems.add("too_many_operation_groups")
            return
        totals = groups.setdefault(group, {})
        for definition in self.expense_definitions:
            totals.setdefault(definition.id, Decimal(0))
            try:
                value = exact_decimal(row[definition.fields[0]])
                totals[definition.id] = _add(
                    totals.get(definition.id, Decimal(0)), value
                )
            except (KeyError, ValueError):
                errors.add(definition.id)

    def metrics(self, source: SourceReference) -> dict[str, MetricValue]:
        """Вернуть оперативные метрики; неизвестные значения скрывают частичные суммы."""
        ids = (
            (
                "orders_units",
                "cancelled_order_units",
                "orders_without_cancellation",
                "ordered_amount",
            )
            if self.kind == "orders"
            else (
                "operational_sales_units",
                "operational_return_units",
                "operational_net_units",
            )
        )
        values = dict(self.counts)
        values["orders_without_cancellation"] = (
            self.counts["orders_units"] - self.counts["cancelled_order_units"]
        )
        values["ordered_amount"] = self.ordered_amount
        values["operational_net_units"] = (
            self.counts["operational_sales_units"]
            - self.counts["operational_return_units"]
        )
        return {
            name: self._metric(
                name,
                values[name],
                source,
                invalid=name in self.metric_problems,
                currency="account_statistics_currency"
                if name == "ordered_amount"
                else None,
            )
            for name in ids
        }

    def _metric(self, name, value, source, *, invalid=False, currency=None):
        reason = source.reason or (
            "incomplete_source" if source.status != "complete" else None
        )
        reason = reason or (sorted(self.problems)[0] if self.problems else None)
        reason = reason or ("unsupported_metric_input" if invalid else None)
        status = (
            "available"
            if reason is None
            else "unavailable"
            if source.status == "unavailable"
            else "partial"
        )
        return metric_value(
            name,
            value if reason is None else None,
            status=status,
            reason=reason,
            currency=currency,
        )

    def financial_metrics(self, source: SourceReference) -> tuple[dict, dict]:
        """Собрать независимые валюты и диагностические суммы по операциям."""
        finance, expenses = {}, {}
        for currency, values in self.finance.items():
            errors = self.currency_problems.get(currency, set())
            result = {
                name: self._metric(
                    name,
                    value,
                    source,
                    invalid=name in errors,
                    currency=currency,
                )
                for name, value in values.items()
            }
            revenue, units = result["revenue_before_spp"], result["net_realized_units"]
            reason = revenue.reason or units.reason
            if reason:
                result["average_realized_price"] = metric_value(
                    "average_realized_price",
                    None,
                    currency=currency,
                    status="partial",
                    reason=reason,
                )
            elif units.value <= 0 or revenue.exact_value < 0:
                result["average_realized_price"] = metric_value(
                    "average_realized_price",
                    None,
                    currency=currency,
                    status="undefined",
                    reason="non_positive_units_or_negative_revenue",
                )
            else:
                result["average_realized_price"] = metric_value(
                    "average_realized_price",
                    divide_decimal(revenue.exact_value, units.value),
                    currency=currency,
                )
            finance[currency] = result
            expenses[currency] = {
                group: {
                    name: self._metric(
                        name, value, source, invalid=name in errors, currency=currency
                    )
                    for name, value in totals.items()
                }
                for group, totals in self.expenses[currency].items()
            }
        return finance, expenses


def compare_metric(current: MetricValue, previous: MetricValue) -> MetricChange:
    """Посчитать изменение полных метрик одной единицы и валюты до округления.

    Args:
        current: Значение текущей недели с внутренним exact_value.
        previous: Значение базы с тем же ID/валютой/единицей.

    Returns:
        Абсолютное изменение и процент HALF_UP. При нулевой/отрицательной базе
        абсолютное сохраняется, процент None с zero_base/negative_base.
        Несопоставимые или неполные метрики не получают изменения.
    """
    if (current.id, current.unit, current.currency) != (
        previous.id,
        previous.unit,
        previous.currency,
    ):
        return MetricChange(reason="incompatible_metric")
    if current.status != "available" or previous.status != "available":
        return MetricChange(reason="incomplete_metric")
    left, right = current.exact_value, previous.exact_value
    if left is None or right is None:
        return MetricChange(reason="missing_exact_value")
    absolute = _add(Decimal(left), Decimal(right).copy_negate())
    shown = int(absolute) if current.unit == "item" else round_wb_money(absolute)
    if right <= 0:
        return MetricChange(
            absolute=shown, reason="zero_base" if right == 0 else "negative_base"
        )
    # scaleb внутри точного контекста не округляет длинное абсолютное изменение.
    with localcontext() as context:
        context.prec = max(64, len(absolute.as_tuple().digits) + 4)
        percent = divide_decimal(absolute * 100, right)
    return MetricChange(absolute=shown, percent=round_wb_money(percent))


def compare_weeks(
    current: WeekSummary, previous: WeekSummary | None, *, reason: str | None = None
) -> WeekComparison:
    """Сравнить готовые периоды, проверив кабинет, режим и версию методики."""
    if previous is None:
        return WeekComparison(
            reference_period=None,
            status="unavailable",
            reason=reason or "history_unavailable",
        )
    if (current.account_id, current.mode, current.methodology_version) != (
        previous.account_id,
        previous.mode,
        previous.methodology_version,
    ):
        return WeekComparison(
            reference_period=previous.period,
            status="unavailable",
            reason="incompatible_source",
        )
    changes = {
        name: compare_metric(value, previous.operational[name])
        for name, value in current.operational.items()
        if name in previous.operational
    }
    for currency in current.finance.keys() | previous.finance.keys():
        for name in (
            current.finance.get(currency, {}).keys()
            | previous.finance.get(currency, {}).keys()
        ):
            left, right = (
                current.finance.get(currency, {}).get(name),
                previous.finance.get(currency, {}).get(name),
            )
            changes[f"finance/{currency}/{name}"] = (
                compare_metric(left, right)
                if left is not None and right is not None
                else MetricChange(reason="currency_history_unavailable")
            )
    for currency in current.expense_groups.keys() | previous.expense_groups.keys():
        left_groups = current.expense_groups.get(currency, {})
        right_groups = previous.expense_groups.get(currency, {})
        for group in left_groups.keys() | right_groups.keys():
            left_values, right_values = (
                left_groups.get(group, {}),
                right_groups.get(group, {}),
            )
            for name in left_values.keys() | right_values.keys():
                left, right = left_values.get(name), right_values.get(name)
                changes[f"expenses/{currency}/{group}/{name}"] = (
                    compare_metric(left, right)
                    if left is not None and right is not None
                    else MetricChange(reason="operation_history_unavailable")
                )
    has_values = any(change.absolute is not None for change in changes.values())
    return WeekComparison(
        reference_period=previous.period,
        status="available" if has_values else "unavailable",
        reason=None if has_values else "no_comparable_metrics",
        changes=changes,
    )
