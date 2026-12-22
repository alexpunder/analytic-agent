"""Подготовить воспроизводимый недельный ряд продаж для прогноза спроса."""

import hashlib
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal, localcontext
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, Field, model_validator

from src.analytics.wb_weekly import MOSCOW
from src.reports.owners.base import ID, Contract, Date, Exact, Text, require_unique

WEEK = timedelta(days=7)
HISTORY_VERSION = "demand-history-v1"
ONEC_HISTORY_REVISION_PREFIX = "onec-odata-retail-"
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
    captured_at: AwareDatetime | None = None
    mode: Literal["synthetic", "observed"]
    channel: ID
    skus: Annotated[tuple[ID, ...], Field(min_length=1)]
    labels: dict[ID, Text] = Field(default_factory=dict)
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
        if not self.labels.keys() <= scope:
            raise ValueError("Подпись относится к SKU вне истории")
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
        captured_at = self.capture_time()
        if self.mode == "observed" and captured_at is not None:
            captured_day = captured_at.astimezone(MOSCOW).date()
            if any(row.day > captured_day for row in self.movements) or any(
                captured_day - item.week_start < WEEK for item in self.complete_weeks
            ):
                raise ValueError("Наблюдения не могли быть доступны к моменту сбора")
        return self

    def capture_time(self) -> datetime | None:
        """Прочитать время сбора, включая снимки раннего сборщика 1С."""
        if self.captured_at is not None:
            return self.captured_at
        if self.mode == "observed" and self.source_revision.startswith(
            ONEC_HISTORY_REVISION_PREFIX
        ):
            try:
                stamp = datetime.fromisoformat(
                    self.source_revision.removeprefix(ONEC_HISTORY_REVISION_PREFIX)
                )
            except ValueError:
                return None
            if stamp.utcoffset() is not None:
                return stamp
        return None


class DemandWeek(Contract):
    sku: ID
    week_start: Date
    sold_units: Decimal | None
    returned_units: Decimal | None
    net_units: Decimal | None


class DemandCutoff(Contract):
    decision_at: AwareDatetime
    availability: Literal["snapshot", "retrospective", "synthetic"]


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
    captured_at: AwareDatetime | None = None
    cutoff: DemandCutoff | None = None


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
        captured_at=data.capture_time(),
    )


def build_demand_history_as_of(
    data: DemandHistoryInput, cutoff: date | datetime, *, require_snapshot: bool = False
) -> DemandHistory:
    """Использовать только недели, целиком завершившиеся к дате решения."""
    if isinstance(cutoff, datetime):
        if cutoff.utcoffset() is None:
            raise ValueError("Момент решения должен содержать часовой пояс")
        decision_at = cutoff.astimezone(MOSCOW)
    else:
        decision_at = datetime.combine(cutoff, time.min, tzinfo=MOSCOW)
    captured_at = data.capture_time()
    if data.mode == "synthetic":
        availability = "synthetic"
    elif captured_at is not None and captured_at <= decision_at:
        availability = "snapshot"
    else:
        availability = "retrospective"
    if require_snapshot and availability != "snapshot":
        raise ValueError(
            "Нет рабочего снимка с подтверждённым временем сбора к моменту решения"
        )
    cutoff_day = decision_at.date()
    end = min(data.end_exclusive, cutoff_day - timedelta(days=cutoff_day.weekday()))
    if end <= data.start:
        raise ValueError("К дате решения в наборе нет закрытых недель")
    coverage = tuple(week for week in data.complete_weeks if week.week_start < end)
    skus = {week.sku for week in coverage}
    if not skus:
        raise ValueError("К дате решения в наборе нет покрытых недель по SKU")
    history = build_demand_history(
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
    return history.model_copy(
        update={
            "cutoff": DemandCutoff(decision_at=decision_at, availability=availability)
        }
    )
