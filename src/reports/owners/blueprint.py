"""Пустой шаблон: чистая сборка DTO, без источников, SQLite, агента и интерфейса."""

from datetime import date, timedelta

from src.reports.owners.models import (
    MonthlyOwnerReportRequest,
    MonthPeriod,
    OwnerReportRequest,
    ReportPeriods,
    WeekPeriod,
)


def build_periods(request: OwnerReportRequest, *, as_of: date) -> ReportPeriods:
    """Разрешить текущую, предыдущую и годовую ISO-недели, включая отсутствие недели 53.

    Args:
        request: Проверенный запрос с явным понедельником; относительных дат нет.
        as_of: Сегодняшняя календарная дата в Europe/Moscow от вызывающего кода.

    Returns:
        Включительные границы недель; без YoY — явная причина отсутствия пары.

    Raises:
        ValueError: Неделя ещё не завершена. Проверка не выполняется при чтении
            сохранённого DTO: старый отчёт не зависит от сегодняшней даты.
    """
    if type(as_of) is not date:
        raise ValueError("as_of должна быть календарной датой, без времени")
    current = WeekPeriod(
        start=request.week_start, end=request.week_start + timedelta(days=6)
    )
    if current.end >= as_of:
        raise ValueError("Для недельного отчёта нужна завершённая неделя")
    previous = WeekPeriod(
        start=current.start - timedelta(days=7), end=current.end - timedelta(days=7)
    )
    year_ago = None
    reason = "Годовое сравнение не запрошено"
    if request.include_yoy:
        year, week, _ = current.start.isocalendar()
        try:
            start = date.fromisocalendar(year - 1, week, 1)
        except ValueError:
            reason = "В предыдущем ISO-году отсутствует неделя 53"
        else:
            year_ago = WeekPeriod(start=start, end=start + timedelta(days=6))
            reason = None
    return ReportPeriods(
        current=current, previous=previous, year_ago=year_ago, year_ago_reason=reason
    )


def build_monthly_periods(
    request: MonthlyOwnerReportRequest, *, as_of: date
) -> ReportPeriods:
    """Разрешить открытый месяц по последний завершённый день включительно."""
    current = MonthPeriod(
        kind=request.kind, start=request.month_start, end=request.through
    )
    if current.end >= as_of:
        raise ValueError("Граница месяца должна приходиться на завершённый день")
    previous_start = current.previous_start
    year_ago = (
        current.comparable(current.start.replace(year=current.start.year - 1))
        if request.include_yoy
        else None
    )
    return ReportPeriods(
        current=current,
        previous=current.comparable(previous_start),
        year_ago=year_ago,
        year_ago_reason=None if year_ago else "Годовое сравнение не запрошено",
    )
