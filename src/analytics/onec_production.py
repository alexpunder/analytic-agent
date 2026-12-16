"""Выпуск по явным ID участков; табель — отдельный вход, ставки не угадываются."""

from datetime import date
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Literal

from pydantic import AwareDatetime, Field, field_validator

from src.analytics.contracts import AnalysisPeriod
from src.analytics.onec_contracts import ID, Contract, Exact
from src.analytics.wb_weekly import MOSCOW, iso_week_period


class ProductionLine(Contract):
    line_id: ID
    document_id: ID
    product_id: ID
    occurred_at: AwareDatetime
    quantity: Exact
    posted: bool = True

    @field_validator("quantity", mode="before")
    @classmethod
    def exact_input(cls, value):
        if isinstance(value, float | bool):
            raise ValueError("Нужно точное количество")
        return value


class ProductionSource(Contract):
    source_id: ID
    period: AnalysisPeriod
    status: Literal["complete", "partial", "unavailable"]
    lines: tuple[ProductionLine, ...] = Field(max_length=10000)


class ProductionPolicy(Contract):
    product_areas: dict[ID, Literal["candles", "diffusers", "gshb"]] = Field(
        max_length=1000
    )
    excluded_product_ids: tuple[ID, ...] = Field(default=(), max_length=1000)


def calculate_production(
    source: ProductionSource, policy: ProductionPolicy, week: date, *, as_of: date
) -> dict:
    """Посчитать выпуск, не выдавая отсутствие табеля за нулевое время.

    Args:
        source: Нормализованные документы выпуска, положительные количества.
        policy: Явные ID готовых товаров/участков и исключения полуфабрикатов,
            наборов, палочек и услуг; похожесть названий не используется.
        week: Понедельник закрытой недели в Москве.
        as_of: Сегодня в Москве для проверки закрытия недели.
    Returns:
        Выпуск по участкам и общий выпуск. Неизвестный product_id, конфликт,
        неполный источник дают null. Без отдельного табеля hours/productivity/
        estimated_labor равны null. Ставки ноября 2026 не подставляются.
        Расчёт не утверждает схему/правила корректировок реальной УНФ.
    """
    period = iso_week_period(week, as_of=as_of)
    issues = []
    if source.status != "complete" or source.period != period:
        issues.append("source_incomplete_or_wrong_period")
    rows = {}
    totals = dict.fromkeys(("candles", "diffusers", "gshb"), Decimal(0))
    for row in source.lines:
        if not period.start <= row.occurred_at.astimezone(MOSCOW).date() <= period.end:
            continue
        if row.line_id in rows and rows[row.line_id] != row:
            issues.append("conflicting_line_id")
        rows[row.line_id] = row
    with localcontext() as context:
        context.prec = 64
        for row in rows.values():
            if not row.posted or row.product_id in policy.excluded_product_ids:
                continue
            area = policy.product_areas.get(row.product_id)
            if area is None:
                issues.append("unmapped_product")
            else:
                totals[area] += row.quantity
        output = sum(totals.values(), Decimal(0)) if not issues else None
    return {
        "status": "unavailable"
        if source.status == "unavailable"
        else "partial"
        if issues
        else "complete",
        "metrics": {
            "output_units": output,
            "hours": None,
            "productivity": None,
            "estimated_labor": None,
        },
        "areas": {
            area: {
                "output_units": total if not issues else None,
                "hours": None,
                "productivity": None,
                "estimated_labor": None,
            }
            for area, total in totals.items()
        },
        "warnings": tuple(
            dict.fromkeys(
                [
                    *issues,
                    "Табель и действующие ставки не подключены; ФОТ не рассчитан.",
                ]
            )
        ),
    }
