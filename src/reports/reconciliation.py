"""Офлайн-сверка выбранных показателей снимка WB с явными контрольными итогами."""

from datetime import UTC, datetime
from decimal import Decimal, localcontext
from typing import Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from src.analytics.contracts import AnalysisPeriod
from src.analytics.wb_methodology import get_wb_methodology, get_wb_metric_definition
from src.integrations.wildberries.config import WBSettings
from src.reports.wb import WBReport


class ControlMetric(BaseModel):
    """Один итог: исходное определение подтверждается человеком, а не моделью."""

    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=100)
    unit: Literal["item", "money", "money_per_item", "percent"]
    currency: str | None = Field(default=None, min_length=1, max_length=40)
    value: Decimal = Field(max_digits=30, decimal_places=8)
    tolerance: Decimal = Field(
        default=Decimal("0"), ge=0, max_digits=30, decimal_places=8
    )
    definitions_match: bool = Field(strict=True)

    @field_validator("value", "tolerance", mode="before")
    @classmethod
    def exact_input(cls, value):
        """В JSON задавайте десятичные значения строкой; float/bool запрещены."""
        if isinstance(value, (bool, float)):
            raise ValueError("Для точного числа используйте десятичную строку или int")
        return value

    @model_validator(mode="after")
    def finite_units(self):
        if not self.value.is_finite() or not self.tolerance.is_finite():
            raise ValueError("Числа должны быть конечными")
        if self.unit == "item" and any(
            v != v.to_integral_value() for v in (self.value, self.tolerance)
        ):
            raise ValueError("Количество и допуск задаются целыми единицами")
        return self


class WBControlTotals(BaseModel):
    """Контроль текущей недели: период включительный, определения и валюта явные."""

    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1] = 1
    account_id: str = Field(min_length=1, max_length=100)
    mode: Literal["mock", "live"]
    period: AnalysisPeriod
    timezone: Literal["Europe/Moscow"]
    methodology_version: str = Field(min_length=1, max_length=100)
    source_name: str = Field(min_length=1, max_length=200)
    metrics: list[ControlMetric] = Field(min_length=1, max_length=25)

    @model_validator(mode="after")
    def unique_metrics(self):
        keys = [(m.id, m.currency) for m in self.metrics]
        if len(keys) != len(set(keys)):
            raise ValueError("Контрольный показатель/валюта повторяются")
        return self


class ReconciliationRow(BaseModel):
    id: str
    currency: str | None
    unit: str
    status: Literal["matched", "mismatch", "unavailable", "not_comparable"]
    expected: Decimal
    tolerance: Decimal
    actual: Decimal | None = None
    difference: Decimal | None = None
    reason: str | None = None


class WBReconciliation(BaseModel):
    schema_version: Literal[1] = 1
    checked_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    report_id: str
    revision: int
    account_id: str
    period: AnalysisPeriod
    methodology_version: str
    mode: Literal["mock", "live"]
    report_data_status: str
    source_name: str
    rows: list[ReconciliationRow]
    status: Literal["matched", "mismatch", "unavailable", "not_comparable"]
    limitation: str = "Сверены только перечисленные показатели текущей недели. Совпадение не доказывает полноту отчёта, права токена или совместимость рабочего API."


def reconcile_wb_report(report: WBReport, control: WBControlTotals) -> WBReconciliation:
    """Сверить сохранённые значения без API, модели и повторного расчёта отчёта.

    Args:
        report: Готовый снимок WBReport, прочитанный в области владельца/кабинета.
        control: Контрольные итоги за тот же период, режим и кабинет. Человек
            подтверждает одинаковые определения, даты и возвраты через
            definitions_match; функция не выводит эквивалентность из названия.
            Допуск задаётся заранее в тех же единицах, по умолчанию нулевой.

    Returns:
        Строки matched/mismatch/unavailable/not_comparable, точная разность
        actual − expected и общий статус. Partial/null не сравниваются как ноль;
        requires_inputs не становится известным из контроля. Чужой период,
        кабинет, режим, версия, единицы или неподтверждённое определение дают
        not_comparable. Деньги считаются Decimal, валюта не конвертируется.
        Источники и версия отчёта не изменяются; исходных строк в результате нет.
    """
    view = report.summary
    scope_matches = (
        view.account_id == control.account_id
        and view.mode == control.mode
        and view.period == control.period
        and view.timezone == control.timezone
        and view.methodology_version == control.methodology_version
        and view.methodology_version == get_wb_methodology().version
    )
    rows = []
    for metric in control.metrics:
        row = ReconciliationRow(
            id=metric.id,
            currency=metric.currency,
            unit=metric.unit,
            expected=metric.value,
            tolerance=metric.tolerance,
            status="not_comparable",
        )
        if not scope_matches:
            row.reason = (
                "Не совпадают кабинет, режим, период, часовой пояс или версия методики"
            )
        elif not metric.definitions_match:
            row.reason = "Соответствие определений, дат и возвратов не подтверждено"
        else:
            try:
                definition = get_wb_metric_definition(metric.id)
            except KeyError:
                definition = None
            matches = [
                m
                for m in view.metrics
                if m.id == metric.id and m.currency == metric.currency
            ]
            if definition is None or definition.availability == "requires_inputs":
                row.reason = (
                    "Нет поддержанного определения показателя без внешних входов"
                )
            elif (
                definition.unit != metric.unit
                or len(matches) != 1
                or matches[0].unit != metric.unit
            ):
                row.reason = "Не совпадают показатель, единицы или валюта; значение не подбирается автоматически"
            elif (
                matches[0].current.status != "available"
                or matches[0].current.value is None
            ):
                row.status = "unavailable"
                row.reason = (
                    matches[0].current.reason or "Значение отчёта не подтверждено"
                )
            else:
                row.actual = Decimal(matches[0].current.value)
                with localcontext() as context:
                    places = min(
                        row.actual.as_tuple().exponent, row.expected.as_tuple().exponent
                    )
                    context.prec = max(
                        64,
                        max(row.actual.adjusted(), row.expected.adjusted())
                        - places
                        + 3,
                    )
                    row.difference = row.actual - row.expected
                    row.status = (
                        "matched"
                        if abs(row.difference) <= row.tolerance
                        else "mismatch"
                    )
        rows.append(row)
    statuses = {row.status for row in rows}
    status = next(
        s
        for s in ("not_comparable", "unavailable", "mismatch", "matched")
        if s in statuses
    )
    return WBReconciliation(
        report_id=report.report_id,
        revision=report.revision,
        account_id=view.account_id,
        period=view.period,
        methodology_version=view.methodology_version,
        mode=view.mode,
        report_data_status=view.status,
        source_name=control.source_name,
        rows=rows,
        status=status,
    )


def wb_pilot_preflight(settings: WBSettings) -> dict:
    """Проверить только наличие настроек, не токен, права или доступность API.

    Возвращает безопасные признаки и причины неготовности live-пилота. Секрет,
    кабинет, URL, выгрузки и содержимое токена не возвращаются. Нет сети, SQLite
    и переключения режима. ready_to_attempt означает только готовность настроек.
    """
    checks = {
        "integration_enabled": settings.enabled,
        "live_mode_explicit": settings.mode == "live",
        "token_present": bool(settings.api_token.get_secret_value().strip()),
        "account_explicit": settings.account_id.strip() not in {"", "default"},
    }
    return {
        "checks": checks,
        "ready_to_attempt": all(checks.values()),
        "access_verified": False,
        "note": "Проверено только наличие настроек. Сеть не использовалась; права, категории токена и API не проверены.",
    }
