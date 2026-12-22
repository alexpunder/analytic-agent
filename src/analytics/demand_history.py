"""Подготовить воспроизводимый недельный ряд продаж для прогноза спроса."""

import hashlib
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, localcontext
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from src.reports.owners.base import ID, Contract, Date, Exact, require_unique

WEEK = timedelta(days=7)
HISTORY_VERSION = "demand-history-v1"
Quantity = Annotated[Exact, Field(ge=0)]


class DemandMovement(Contract):
    """Одна нормализованная строка источника в сопоставимых штуках SKU."""

    row_id: ID
    sku: ID
    day: Date
    kind: Literal["sale", "return"]
    units: Quantity


class DemandCoverage(Contract):
    """Подтверждена полная неделя для SKU, включая продажи и возвраты."""

    sku: ID
    week_start: Date


class DemandWeekIssue(Contract):
    week_start: Date
    code: ID


class DemandHistoryInput(Contract):
    source_revision: ID
    mode: Literal["synthetic", "observed"]
    channel: ID
    skus: Annotated[tuple[ID, ...], Field(min_length=1)]
    start: Date
    end_exclusive: Date
    movements: tuple[DemandMovement, ...]
    complete_weeks: tuple[DemandCoverage, ...]
    week_issues: tuple[DemandWeekIssue, ...] = ()

    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        if (
            self.start.weekday()
            or self.end_exclusive.weekday()
            or self.start >= self.end_exclusive
        ):
            raise ValueError("Нужен непустой диапазон между понедельниками")
        require_unique(self.skus, "SKU")
        require_unique([row.row_id for row in self.movements], "строка источника")
        require_unique(
            [(item.sku, item.week_start) for item in self.complete_weeks],
            "покрытие SKU и недели",
        )
        require_unique([issue.week_start for issue in self.week_issues], "сбой недели")
        failed_weeks = {issue.week_start for issue in self.week_issues}
        scope = set(self.skus)
        if any(
            row.sku not in scope or not self.start <= row.day < self.end_exclusive
            for row in self.movements
        ):
            raise ValueError("Строка вне диапазона истории или списка SKU")
        if any(
            item.sku not in scope
            or item.week_start.weekday()
            or not self.start <= item.week_start < self.end_exclusive
            for item in self.complete_weeks
        ):
            raise ValueError("Покрытие вне диапазона истории или списка SKU")
        if any(
            day.weekday() or not self.start <= day < self.end_exclusive
            for day in failed_weeks
        ) or any(item.week_start in failed_weeks for item in self.complete_weeks):
            raise ValueError(
                "Сбой вне диапазона или неделя со сбоем объявлена покрытой"
            )
        return self


class DemandWeek(Contract):
    sku: ID
    week_start: Date
    sold_units: Decimal | None
    returned_units: Decimal | None
    net_units: Decimal | None


class DemandHistory(Contract):
    version: Literal["demand-history-v1"] = HISTORY_VERSION
    history_id: ID
    source_revision: ID
    mode: Literal["synthetic", "observed"]
    channel: ID
    start: Date
    end_exclusive: Date
    weeks: tuple[DemandWeek, ...]
    week_issues: tuple[DemandWeekIssue, ...] = ()


def build_demand_history(data: DemandHistoryInput) -> DemandHistory:
    """Вычесть возвраты по их дате и сохранить пропуски как неизвестные значения."""
    completed = {(item.sku, item.week_start) for item in data.complete_weeks}
    quantities: defaultdict[tuple[str, Date, str], Decimal] = defaultdict(Decimal)
    with localcontext() as context:
        context.prec = 48
        for row in data.movements:
            week = row.day - timedelta(days=row.day.weekday())
            if (row.sku, week) in completed:
                quantities[row.sku, week, row.kind] += row.units
        weeks = []
        week = data.start
        skus = sorted(data.skus)
        while week < data.end_exclusive:
            for sku in skus:
                sold = returned = net = None
                if (sku, week) in completed:
                    sold = quantities[sku, week, "sale"]
                    returned = quantities[sku, week, "return"]
                    net = sold - returned
                weeks.append(
                    DemandWeek(
                        sku=sku,
                        week_start=week,
                        sold_units=sold,
                        returned_units=returned,
                        net_units=net,
                    )
                )
            week += WEEK

    canonical = data.model_copy(
        update={
            "skus": tuple(skus),
            "movements": tuple(sorted(data.movements, key=lambda row: row.row_id)),
            "complete_weeks": tuple(
                sorted(
                    data.complete_weeks, key=lambda item: (item.week_start, item.sku)
                )
            ),
            "week_issues": tuple(
                sorted(data.week_issues, key=lambda issue: issue.week_start)
            ),
        }
    )
    canonical_json = canonical.model_dump_json(exclude_defaults=True)
    digest = hashlib.sha256(f"{HISTORY_VERSION}\n{canonical_json}".encode()).hexdigest()
    return DemandHistory(
        history_id=digest,
        source_revision=data.source_revision,
        mode=data.mode,
        channel=data.channel,
        start=data.start,
        end_exclusive=data.end_exclusive,
        weeks=tuple(weeks),
        week_issues=canonical.week_issues,
    )


def build_demand_history_as_of(data: DemandHistoryInput, cutoff: date) -> DemandHistory:
    """Использовать только недели, целиком завершившиеся к дате решения."""
    end = min(data.end_exclusive, cutoff - timedelta(days=cutoff.weekday()))
    if end <= data.start:
        raise ValueError("К дате решения в наборе нет закрытых недель")
    coverage = tuple(week for week in data.complete_weeks if week.week_start < end)
    skus = {week.sku for week in coverage}
    if not skus:
        raise ValueError("К дате решения в наборе нет покрытых недель по SKU")
    return build_demand_history(
        data.model_copy(
            update={
                "skus": tuple(sorted(skus)),
                "end_exclusive": end,
                "movements": tuple(
                    row for row in data.movements if row.day < end and row.sku in skus
                ),
                "complete_weeks": coverage,
                "week_issues": tuple(
                    issue for issue in data.week_issues if issue.week_start < end
                ),
            }
        )
    )
