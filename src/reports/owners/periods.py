"""Единый выбор календарных границ для рабочих отчётов и кнопок."""

from calendar import monthrange
from contextvars import ContextVar
from datetime import date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from src.reports.owners.blueprint import build_periods
from src.reports.owners.constants import TIMEZONE
from src.reports.owners.models import (
    MonthlyOwnerReportRequest,
    OwnerReportRequest,
    calendar_start,
)

Kind = Literal["week", "month", "half_year", "year"]
Relative = Literal["last_closed", "current"]
Request = OwnerReportRequest | MonthlyOwnerReportRequest


turn_day: ContextVar[date | None] = ContextVar("turn_day", default=None)


def moscow_today() -> date:
    return turn_day.get() or datetime.now(ZoneInfo(TIMEZONE)).date()


def report_request(
    kind: Kind,
    *,
    period: Relative | None = None,
    start: date | None = None,
    through: date | None = None,
    available: date | None = None,
    include_yoy: bool = True,
    today: date | None = None,
) -> Request:
    """Выбрать один относительный или явно заданный период по Москве.

    Граница доступности ограничивает автоматический срез календарного отчёта.
    Закрытые недели не укорачиваются из-за неполноты одного источника.
    """
    now = today or moscow_today()
    if (start is None) == (period is None) or period not in (
        None,
        "current",
        "last_closed",
    ):
        raise ValueError("Укажите начало периода или один относительный период.")
    if kind == "week":
        if through is not None or period == "current":
            raise ValueError("Для сводки нужна завершённая неделя.")
        request = OwnerReportRequest(
            week_start=start or now - timedelta(days=now.weekday() + 7),
            include_yoy=include_yoy,
        )
        build_periods(request, as_of=now)
        return request
    if kind not in ("month", "half_year", "year"):
        raise ValueError("Неизвестный тип периода.")
    if start is None:
        start = calendar_start(now, kind)
        if period == "last_closed":
            start = calendar_start(start - timedelta(days=1), kind)
    stop = start.month + {"month": 0, "half_year": 5, "year": 11}[kind]
    if calendar_start(start, kind) != start:
        raise ValueError("Укажите первый день календарного периода.")
    end = date(start.year, stop, monthrange(start.year, stop)[1])
    limit = min(now - timedelta(days=1), available or end, end)
    if limit < start or (through is not None and through > limit):
        raise ValueError("В выбранных границах нет завершённых доступных дней.")
    return MonthlyOwnerReportRequest(
        kind=kind, month_start=start, through=through or limit, include_yoy=include_yoy
    )
