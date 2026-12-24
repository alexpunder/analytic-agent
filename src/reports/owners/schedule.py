"""Подготовить время запуска и период сводки без чтения источников."""

from datetime import datetime, time, timedelta
from typing import Literal, Self
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, Field, model_validator

from src.reports.owners.base import Contract
from src.reports.owners.constants import TIMEZONE
from src.reports.owners.models import WeekPeriod

MOSCOW = ZoneInfo(TIMEZONE)
WEEK = timedelta(weeks=1)


class WeeklyReportSchedule(Contract):
    """Московское время выбранного дня для каждой закрытой недели."""

    weekday: int = Field(default=0, ge=0, le=6)
    start_time: time = time(10, 28)
    ready_by: time = time(12)

    @model_validator(mode="after")
    def validate_times(self) -> Self:
        if self.start_time.tzinfo is not None or self.ready_by.tzinfo is not None:
            raise ValueError(
                "Укажите местное время без смещения, используется Europe/Moscow"
            )
        if self.ready_by <= self.start_time:
            raise ValueError("Время готовности должно быть позже времени запуска")
        return self


class WeeklyReportSlot(Contract):
    period: WeekPeriod
    checked_at: AwareDatetime
    scheduled_at: AwareDatetime
    deadline_at: AwareDatetime
    next_scheduled_at: AwareDatetime
    phase: Literal["waiting", "due", "late"]


def plan_weekly_report(
    as_of: datetime, schedule: WeeklyReportSchedule
) -> WeeklyReportSlot:
    """Определить недельный слот по московскому календарю без побочных эффектов."""
    if as_of.utcoffset() is None:
        raise ValueError("Укажите момент проверки с часовым поясом")
    now = as_of.astimezone(MOSCOW)
    monday = now.date() - timedelta(days=now.weekday())
    day = monday + timedelta(days=schedule.weekday)
    scheduled_at = datetime.combine(day, schedule.start_time, MOSCOW)
    deadline_at = datetime.combine(day, schedule.ready_by, MOSCOW)
    if now < scheduled_at:
        phase = "waiting"
    elif now < deadline_at:
        phase = "due"
    else:
        phase = "late"
    return WeeklyReportSlot(
        period=WeekPeriod(start=monday - WEEK, end=monday - timedelta(days=1)),
        checked_at=now,
        scheduled_at=scheduled_at,
        deadline_at=deadline_at,
        next_scheduled_at=scheduled_at if phase == "waiting" else scheduled_at + WEEK,
        phase=phase,
    )
