"""Офлайн-контроль выбранных метрик розницы; не проверка доступа к рабочей базе."""

from datetime import UTC, datetime
from decimal import Decimal, localcontext
from typing import Literal

from pydantic import Field, StrictBool, field_validator, model_validator

from src.analytics.contracts import AnalysisPeriod
from src.analytics.onec_contracts import ID, METRICS, Contract
from src.integrations.onec.config import OneCSettings
from src.reports.onec import RetailReport


class OneCControlMetric(Contract):
    id: Literal["revenue", "sale_checks", "units", "average_check", "items_per_check"]
    unit: Literal["RUB", "checks", "units", "RUB/check", "units/check"]
    value: Decimal = Field(max_digits=30, decimal_places=4)
    tolerance: Decimal = Field(
        default=Decimal(0), ge=0, max_digits=30, decimal_places=4
    )
    definitions_match: StrictBool

    @field_validator("value", "tolerance", mode="before")
    @classmethod
    def exact_input(cls, value):
        if isinstance(value, float | bool):
            raise ValueError("Контрольные числа задаются точными строками/целыми")
        return value


class OneCControlTotals(Contract):
    database_id: ID
    mode: Literal["mock", "live"]
    period: AnalysisPeriod
    timezone: Literal["Europe/Moscow"]
    methodology_version: ID
    source_name: str = Field(min_length=1, max_length=200)
    metrics: tuple[OneCControlMetric, ...] = Field(min_length=1, max_length=5)

    @model_validator(mode="after")
    def unique(self):
        if len({m.id for m in self.metrics}) != len(self.metrics):
            raise ValueError("Повтор контрольной метрики")
        return self


def onec_preflight(settings: OneCSettings) -> dict:
    """Показать только признаки настроек без сети, секретов и обещания live-готовности."""
    return {
        "status": "offline_preparation_only",
        "enabled": settings.enabled,
        "mode": settings.mode,
        "token_present": bool(settings.access_token.get_secret_value().strip()),
        "database_id_explicit": settings.database_id
        not in {"synthetic", "default", ""},
        "operator_profile_assertion": settings.live_profile_confirmed,
        "source_access_tested": False,
        "retail_live_available": False,
        "required_before_live": [
            "actual_endpoint_and_metadata",
            "reviewed_business_mapping",
            "read_only_query_templates",
            "timezone_and_numeric_validation",
            "source_log_redaction",
            "read_permissions_and_disabled_other_commands",
            "control_week_and_totals",
        ],
    }


def reconcile_onec_report(report: RetailReport, control: OneCControlTotals) -> dict:
    """Сверить точные готовые значения снимка с выбранными контрольными итогами.

    Args:
        report: Сохранённый отчёт своей области, без обновления/пересчёта.
        control: Явные период/база/режим/методика, единицы, допуски и подтверждение
            определения человеком. Числа задаются строками; JSON float запрещён.
    Returns:
        matched/mismatch/unavailable/not_comparable, разности и выбранные метрики.
        matched подтверждает только выбранные определения/значения; это не
        полноценная приёмка, не проверка API/прав/профиля и не снятие live-гейтов.
        При другой базе/периоде/режиме/методике сравнение запрещено.
    """
    summary, week = report.summary, report.summary.current
    compatible = (
        summary.database_id == control.database_id
        and summary.mode == control.mode
        and week.period == control.period
        and summary.timezone == control.timezone
        and summary.methodology_version == control.methodology_version
    )
    rows = []
    with localcontext() as context:
        context.prec = 64
        for item in control.metrics:
            point = week.metrics.get(item.id)
            row = {
                "id": item.id,
                "expected": str(item.value),
                "unit": item.unit,
                "tolerance": str(item.tolerance),
                "actual": None,
                "difference": None,
            }
            if (
                not compatible
                or not item.definitions_match
                or item.unit != METRICS[item.id]["unit"]
            ):
                row["status"] = "not_comparable"
            elif week.status != "complete" or point is None or point.value is None:
                row["status"] = "unavailable"
            else:
                delta = point.value - item.value
                row.update(
                    actual=str(point.value),
                    difference=str(delta),
                    status="matched" if abs(delta) <= item.tolerance else "mismatch",
                )
            rows.append(row)
    states = {r["status"] for r in rows}
    status = next(
        (s for s in ("not_comparable", "unavailable", "mismatch") if s in states),
        "matched",
    )
    return {
        "status": status,
        "checked_at": datetime.now(UTC).isoformat(),
        "report_id": report.report_id,
        "mode": summary.mode,
        "source_name": control.source_name,
        "full_business_acceptance": False,
        "source_access_tested": False,
        "metrics": rows,
    }
