"""Сводка выбранных каналов с явным доказательством непересечения событий."""

from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Literal
from uuid import uuid4

from pydantic import AwareDatetime, Field, StrictInt, field_validator, model_validator

from src.analytics.contracts import AnalysisPeriod
from src.analytics.onec_contracts import ID, Contract

CHANNELS = (
    "retail",
    "online",
    "wholesale",
    "golden_apple",
    "wb",
    "ozon",
    "yandex",
    "lamoda",
)


class RevenueBlock(Contract):
    channel: Literal[
        "retail",
        "online",
        "wholesale",
        "golden_apple",
        "wb",
        "ozon",
        "yandex",
        "lamoda",
    ]
    source_id: ID
    period: AnalysisPeriod
    timezone: Literal["Europe/Moscow"] = "Europe/Moscow"
    mode: Literal["mock"] = "mock"
    currency: str = Field(min_length=1, max_length=20)
    definition_id: str = Field(min_length=1, max_length=100)
    status: Literal["complete", "partial", "unavailable"]
    revenue: Decimal | None = Field(max_digits=30, decimal_places=4)
    # Канонические ID экономических событий, не локальные номера строк разных API.
    economic_event_ids: tuple[ID, ...] | None = Field(default=None, max_length=10000)

    @field_validator("revenue", mode="before")
    @classmethod
    def exact_input(cls, value):
        if isinstance(value, float | bool):
            raise ValueError("Выручка должна быть точной")
        return value


class CompanySummary(Contract):
    summary_id: str
    created_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    mode: Literal["mock"] = "mock"
    methodology_version: Literal["company-demo-v1"] = "company-demo-v1"
    period: AnalysisPeriod
    blocks: tuple[RevenueBlock, ...]
    selected_channels_revenue: Decimal | None
    company_revenue: Decimal | None = None
    cost: Decimal | None = None
    profit: Decimal | None = None
    status: Literal["partial"] = "partial"
    missing_channels: tuple[str, ...]
    limitations: tuple[str, ...]


class SKUCorrespondence(Contract):
    """Явный crosswalk; одинаковые названия товаров не являются соответствием."""

    source_version: ID
    onec_to_wb: dict[ID, StrictInt] = Field(max_length=10000)

    @model_validator(mode="after")
    def unambiguous(self):
        ids = list(self.onec_to_wb.values())
        if any(type(n) is not int or n <= 0 for n in ids) or len(set(ids)) != len(ids):
            raise ValueError("Crosswalk требует явных уникальных положительных nmId")
        return self


def compose_company(
    blocks: list[RevenueBlock], period: AnalysisPeriod
) -> CompanySummary:
    """Сложить только совместимые выбранные mock-каналы; полный отчёт не заявлять.

    Args:
        blocks: Сохранённые итоги с источниками. Для сложения нужны одинаковые
            определения/валюта/период, complete и известные непересекающиеся ID
            экономических событий. Локальные rrdId/UUID разных API сами по себе
            не доказывают непересечение и не должны подставляться как crosswalk.
        period: Единый включительный период сводки в Москве.
    Returns:
        Частичный снимок с выбранной суммой либо null и причинами. Отсутствующие
        каналы перечислены, компания/стоимость/прибыль остаются null. Это только
        демонстрация алгоритма на явной таблице событий, не live P&L.
    Raises:
        ValueError: Пустой/слишком большой набор или повтор канала.
    """
    if not 1 <= len(blocks) <= len(CHANNELS) or len({b.channel for b in blocks}) != len(
        blocks
    ):
        raise ValueError("Нужны уникальные каналы")
    issues, events = [], set()
    if len({b.source_id for b in blocks}) != len(blocks):
        issues.append("source_reused_across_channels")
    for block in blocks:
        if (
            block.period != period
            or block.status != "complete"
            or block.revenue is None
        ):
            issues.append("incompatible_or_incomplete_source")
        if block.economic_event_ids is None:
            issues.append("economic_coverage_unknown")
        else:
            keys = set(block.economic_event_ids)
            if not keys and block.revenue != 0:
                issues.append("economic_coverage_unknown")
            if len(keys) != len(block.economic_event_ids) or keys & events:
                issues.append("overlapping_economic_events")
            events.update(keys)
    if (
        len({b.currency for b in blocks}) != 1
        or len({b.definition_id for b in blocks}) != 1
    ):
        issues.append("currency_or_definition_mismatch")
    with localcontext() as context:
        context.prec = 64
        total = (
            sum((b.revenue for b in blocks), Decimal(0)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            if not issues
            else None
        )
    missing = tuple(c for c in CHANNELS if c not in {b.channel for b in blocks})
    return CompanySummary(
        summary_id=str(uuid4()),
        period=period,
        blocks=tuple(blocks),
        selected_channels_revenue=total,
        missing_channels=missing,
        limitations=tuple(
            dict.fromkeys(
                [
                    *issues,
                    "Демонстрационная сводка выбранных каналов, не полный отчёт компании.",
                    "Нет себестоимости/маржи/прибыли. Коэффициенты Раска не применяются.",
                ]
            )
        ),
    )


def comparable_company(current: CompanySummary, reference: CompanySummary) -> dict:
    """Сравнить только общий явно заданный состав, отдельно от текущего итога."""
    common = sorted(
        {b.channel for b in current.blocks} & {b.channel for b in reference.blocks}
    )
    if not common:
        return {
            "channels": [],
            "absolute": None,
            "percent": None,
            "reason": "no_comparable_channels",
        }
    for channel in common:
        a = next(b for b in current.blocks if b.channel == channel)
        b = next(b for b in reference.blocks if b.channel == channel)
        if (a.currency, a.definition_id) != (b.currency, b.definition_id):
            return {
                "channels": common,
                "absolute": None,
                "percent": None,
                "reason": "currency_or_definition_mismatch",
            }
    now = compose_company(
        [b for b in current.blocks if b.channel in common], current.period
    )
    before = compose_company(
        [b for b in reference.blocks if b.channel in common], reference.period
    )
    a, b = now.selected_channels_revenue, before.selected_channels_revenue
    if a is None or b is None:
        return {
            "channels": common,
            "absolute": None,
            "percent": None,
            "reason": "incomplete_comparable_sources",
        }
    with localcontext() as context:
        context.prec = 64
        return {
            "channels": common,
            "absolute": a - b,
            "percent": ((a - b) / abs(b) * 100).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            if b
            else None,
            "reason": "zero_base" if b == 0 else None,
        }
