"""Сверка показателей с поручением до передачи фактов в чат."""

import re
from dataclasses import dataclass
from typing import Literal

from src.reports.owners.constants import METRIC_SPECS
from src.reports.owners.models import MetricSeries, OwnerReport
from src.reports.owners.presentation import CHANNELS
from src.tools.calendar import PeriodIssue

MARKETS = ("wb", "ozon", "yandex")
PRODUCTION = {
    "recorded_hours",
    "hours",
    "productivity",
    "output_units",
    "timesheet_unallocated_hours",
}
PLATFORM = {"margin_percent", "operating_profit", "cost", "gross_margin"}
Slot = tuple[str, str | None]


@dataclass(frozen=True)
class AnswerValidation:
    """Отсутствующие позиции сохраняются в выдаче, противоречивые числа скрываются."""

    status: Literal["complete", "partial", "absent", "conflict"]
    rows: tuple[tuple[Slot, MetricSeries | None], ...]
    conflicts: frozenset[Slot]


@dataclass(frozen=True)
class AnswerRequirements:
    """Определить требуемые метрики и срезы независимо от навигации модели."""

    report_id: str
    slots: tuple[Slot, ...]

    @classmethod
    def from_intent(cls, report: OwnerReport, intent):
        if intent.period and not intent.period.matches(report.context.periods.current):
            raise PeriodIssue("Выбран другой период. Уточните сводку.")
        slots = []
        for metric in intent.metrics:
            channels = intent.channels
            if not channels:
                if metric in PRODUCTION:
                    channels = (None,)
                elif intent.detail == "channels":
                    channels = tuple(CHANNELS)
                elif metric in {
                    "orders_value",
                    "orders_units",
                    "realized_units",
                    "expense_sales_commission",
                    "expense_logistics",
                } or re.search("маркетплейс|площадк", intent.prompt, re.I):
                    channels = MARKETS
                elif metric in {"sale_checks", "average_check"}:
                    channels = ("retail",)
                elif metric in {"average_shipment", "clients", "top5_share"}:
                    channels = ("wholesale", "golden_apple", "online")
                else:
                    channels = (None,)
            for channel in channels:
                key = (
                    "rask_" + metric
                    if channel in MARKETS and metric in PLATFORM
                    else metric
                )
                if key not in METRIC_SPECS:
                    raise PeriodIssue("Уточните показатель отчёта.")
                slots.append((key, channel))
        return cls(report.id, tuple(dict.fromkeys(slots)))

    def validate(self, report: OwnerReport):
        """Первая секция задаёт приоритет, остальные проверяют точный ключ и конфликт."""
        if report.id != self.report_id:
            raise PeriodIssue("Версия изменилась. Выберите нужную сводку.")
        indexed = {slot: [] for slot in self.slots}
        conflicts = set()
        sources = {s.id for s in report.sources}
        for section in report.sections:
            for series in section.metric_series():
                p = series.current
                slot = (p.definition_id, p.channel)
                if (
                    slot not in indexed
                    or p.dimension
                    or p.id.endswith(("/previous", "/year_ago"))
                ):
                    continue
                if (
                    p.period != report.context.periods.current
                    or p.unit != METRIC_SPECS[slot[0]][1]
                ):
                    continue
                if p.value is not None and (
                    not p.source_refs or not set(p.source_refs) <= sources
                ):
                    continue
                indexed[slot].append(series)
        rows = []
        for slot, items in indexed.items():
            present = [s for s in items if s.current.value is not None]
            if len({(s.current.value, s.current.currency) for s in present}) > 1:
                conflicts.add(slot)
                rows.append((slot, None))
            else:
                rows.append((slot, next(iter(present or items), None)))
        count = sum(bool(s and s.current.value is not None) for _, s in rows)
        status = (
            "conflict"
            if conflicts
            else "absent"
            if not count
            else "partial"
            if count < len(rows)
            else "complete"
        )
        return AnswerValidation(status, tuple(rows), frozenset(conflicts))
