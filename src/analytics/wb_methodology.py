"""Версионируемые определения WB и нормализация обычных финансовых операций.

Это расчётный контракт прямого WB API, не исследовательский процедурный навык.
Сервис недельной сводки подключается отдельно; старые wb-source-summary-v1
агрегаты остаются суммами исходных полей и не меняют смысл задним числом.
"""

from collections.abc import Mapping
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class MetricDefinition(BaseModel):
    """Определение показателя; формула — описание, не исполняемый код."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    title: str = Field(min_length=1)
    unit: Literal["item", "money", "money_per_item", "percent"]
    source: Literal["orders", "sales", "finance", "derived", "external"]
    date_field: str
    fields: tuple[str, ...]
    formula: str = Field(min_length=1)
    availability: Literal["defined", "requires_inputs"] = "defined"
    limitations: tuple[str, ...]


class OperationRule(BaseModel):
    """Точное соответствие документа/операции; новые операции не угадываются."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    document: str
    operation: str
    kind: Literal["sale", "return", "non_revenue"]


class WBMethodology(BaseModel):
    """Неизменяемый снимок методики для будущего запуска аналитики."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    version: str = Field(min_length=1)
    reviewed_on: date
    status: Literal["technical_definition_pending_live_reconciliation"]
    timezone: Literal["Europe/Moscow"]
    rounding: Literal["ROUND_HALF_UP"]
    money_places: Literal[2]
    percent_places: Literal[2]
    operation_rules: tuple[OperationRule, ...]
    metrics: tuple[MetricDefinition, ...]

    @model_validator(mode="after")
    def unique_keys(self) -> "WBMethodology":
        """Отклонить неоднозначные ID метрик и пары операций при загрузке файла."""
        ids = [m.id for m in self.metrics]
        pairs = [(r.document, r.operation) for r in self.operation_rules]
        if len(set(ids)) != len(ids) or len(set(pairs)) != len(pairs):
            raise ValueError("Повтор ID метрики или пары финансовой операции")
        return self


@lru_cache(maxsize=1)
def get_wb_methodology() -> WBMethodology:
    """Прочитать локальную методику WB без сети, данных кабинета и вычислений.

    Returns:
        Неизменяемая методика с версией, определениями показателей и правилами
        распознавания операций. Это техническая спецификация, не одобрение live.

    Raises:
        ValueError: Файл методики некорректен или содержит неоднозначные правила.
        OSError: Локальный файл недоступен.
    """
    path = Path(__file__).parent / "assets" / "wb_methodology.json"
    return WBMethodology.model_validate_json(path.read_text(encoding="utf-8"))


def get_wb_metric_definition(metric_id: str) -> MetricDefinition:
    """Найти точное определение WB-метрики по ID, не загружая данные.

    Args:
        metric_id: ID из metrics результата get_wb_methodology.

    Returns:
        Формула, источник, поля, единицы и ограничения одного показателя.

    Raises:
        KeyError: Такого ID нет; не подменять его похожим названием.
    """
    for metric in get_wb_methodology().metrics:
        if metric.id == metric_id:
            return metric
    raise KeyError(f"Неизвестная метрика WB: {metric_id}")


def exact_decimal(value: str | int | Decimal) -> Decimal:
    """Принять конечную точную сумму; отклонить float, bool, NaN и бесконечность.

    Args:
        value: Десятичная строка источника, целое число или Decimal без float.

    Returns:
        Decimal без округления и изменения знака.

    Raises:
        ValueError: Значение нельзя безопасно использовать в денежном расчёте.
    """
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ValueError("Денежное значение должно быть точным, без float/bool")
    try:
        result = Decimal(value)
    except InvalidOperation as error:
        raise ValueError("Некорректная десятичная сумма") from error
    if not result.is_finite():
        raise ValueError("Сумма должна быть конечной")
    return result


def round_wb_money(value: Decimal) -> Decimal:
    """Округлить итог до копеек HALF_UP; входы и промежуточные суммы не округлять.

    Args:
        value: Конечная точная сумма; float запрещён. Валюта и период проверяются
            вызывающим расчётом, разные валюты здесь не конвертируются.

    Returns:
        Decimal с двумя знаками после запятой; округление половины от нуля.

    Raises:
        ValueError: Неконечное или неточное денежное значение.
    """
    amount = exact_decimal(value)
    with localcontext() as context:
        context.prec = max(
            28, len(amount.as_tuple().digits) + abs(amount.adjusted()) + 4
        )
        return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class FinanceContribution(BaseModel):
    """Вклад одной строки в реализацию; None означает неопределённость, не ноль."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["sale", "return", "non_revenue", "unsupported", "invalid"]
    net_units: int | None
    revenue_before_spp: Decimal | None
    reason: str | None = None


def normalize_finance_contribution(row: Mapping[str, Any]) -> FinanceContribution:
    """Определить вклад обычной продажи/возврата в реализацию до скидок WB.

    Вызывается после проверки схемы, дедупликации и отбора бизнес-даты/валюты.
    Не меняет входную строку, не вычисляет расходы и не объединяет валюты.
    Возврат относится к дате операции даже при заказе в прошлом периоде.

    Args:
        row: Финансовая строка с docTypeName, sellerOperName, quantity и
            retailPriceWithDisc. Поддерживаются только точные пары локальной
            методики; для продажи/возврата quantity должен быть ровно 1.

    Returns:
        FinanceContribution с net_units (+1/-1) и знаковой ценой до СПП для
        обычной продажи/возврата. У известных нетоварных операций вклад нулевой
        только при quantity=0 и нулевой retailPriceWithDisc. Unsupported/invalid
        возвращают денежное None и причину: сводка сообщает о неполноте. При
        известной товарной операции и quantity=1 счётчик сохраняется даже без цены.
        Положительная цена возврата меняет знак один раз; отрицательные цены
        не исправляются через abs. Не использовать retailAmount или forPay
        вместо цены до СПП. Complete загрузки не подтверждает полноту расчёта.
    """
    rule = next(
        (
            r
            for r in get_wb_methodology().operation_rules
            if (r.document, r.operation)
            == (row.get("docTypeName"), row.get("sellerOperName"))
        ),
        None,
    )
    if rule is None:
        return FinanceContribution(
            kind="unsupported",
            net_units=None,
            revenue_before_spp=None,
            reason="Неизвестная пара документа и операции; требуется правило",
        )
    quantity = row.get("quantity")
    expected = 0 if rule.kind == "non_revenue" else 1
    if type(quantity) is not int or quantity != expected:
        return FinanceContribution(
            kind="invalid",
            net_units=None,
            revenue_before_spp=None,
            reason="Неподдержанное количество; требуется сверка",
        )
    sign = -1 if rule.kind == "return" else 1
    known_units = sign if rule.kind != "non_revenue" else None
    try:
        amount = exact_decimal(row["retailPriceWithDisc"])
        if amount < 0:
            raise ValueError("Отрицательная цена требует отдельного правила")
    except (KeyError, ValueError):
        return FinanceContribution(
            kind="invalid",
            net_units=known_units,
            revenue_before_spp=None,
            reason="Нет корректной неотрицательной точной цены до СПП",
        )
    if rule.kind == "non_revenue":
        if amount != 0:
            return FinanceContribution(
                kind="unsupported",
                net_units=None,
                revenue_before_spp=None,
                reason="Нетоварная операция содержит цену; требуется правило",
            )
        return FinanceContribution(
            kind="non_revenue", net_units=0, revenue_before_spp=Decimal(0)
        )
    return FinanceContribution(
        kind=rule.kind,
        net_units=sign,
        revenue_before_spp=amount.copy_negate() if sign == -1 else amount,
    )
