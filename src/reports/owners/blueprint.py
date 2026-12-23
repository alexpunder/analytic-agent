"""Пустой шаблон: чистая сборка DTO, без источников, SQLite, агента и интерфейса."""

from datetime import date, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from src.reports.owners.constants import (
    METHODOLOGY_VERSION,
    SECTION_ORDER,
    SECTION_TITLES,
    TIMEZONE,
)
from src.reports.owners.models import (
    ChannelEconomicsPayload,
    CommercialChannelsPayload,
    MarketplacesPayload,
    MethodologyPayload,
    MonthlyOwnerReportRequest,
    MonthPeriod,
    OwnerReport,
    OwnerReportRequest,
    ProductionProductsPayload,
    ReportContext,
    ReportPeriods,
    RetailPayload,
    SectionResult,
    SummaryPayload,
    WeekPeriod,
)
from src.reports.owners.policies import ReportPolicy, load_demo_policy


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
        if request.include_yoy and request.kind != "year"
        else None
    )
    return ReportPeriods(
        current=current,
        previous=current.comparable(previous_start),
        year_ago=year_ago,
        year_ago_reason=None if year_ago else "Годовое сравнение не запрошено",
    )


def create_empty_report(
    request: OwnerReportRequest,
    *,
    owner_id: str,
    created_at: datetime,
    report_id: str | None = None,
    policy: ReportPolicy | None = None,
) -> OwnerReport:
    """Создать mock-blueprint всех разделов с null/пустыми наборами, без выдуманных чисел.

    Args:
        request: Явная завершённая неделя, сравнения и demo-сценарий.
        owner_id: Владелец из runtime, не из аргументов LLM.
        created_at: Время с часовым поясом; по нему определяется завершённость недели.
        report_id: Необязательный заранее выделенный ID; иначе новый UUID.
        policy: Версионируемая demo-политика; по умолчанию встроенная без ставок.

    Returns:
        Не сохранённый pending/unavailable OwnerReport. Все семь payload существуют,
        данные не получены, каждый раздел имеет причину. Никаких API/LLM-вызовов.

    Raises:
        ValueError: Некорректные даты, naive-время или попытка применить live-политику.
    """
    if created_at.tzinfo is None or created_at.utcoffset() is None:
        raise ValueError("created_at требует часовой пояс")
    policy = policy or load_demo_policy()
    if not policy.demo_only:
        raise ValueError("Пустой mock-шаблон требует demo-политику")
    periods = build_periods(
        request, as_of=created_at.astimezone(ZoneInfo(TIMEZONE)).date()
    )
    payloads = (
        SummaryPayload(),
        ChannelEconomicsPayload(),
        RetailPayload(),
        MarketplacesPayload(),
        CommercialChannelsPayload(),
        ProductionProductsPayload(),
        MethodologyPayload(),
    )
    sections = tuple(
        SectionResult(
            id=id,
            title=SECTION_TITLES[id],
            payload=payload,
            limitations=(
                "Данные ещё не загружены; это пустой демонстрационный шаблон",
            ),
        )
        for id, payload in zip(SECTION_ORDER, payloads, strict=True)
    )
    return OwnerReport(
        id=report_id if report_id is not None else str(uuid4()),
        created_at=created_at,
        context=ReportContext(
            owner_id=owner_id,
            request=request,
            periods=periods,
            mode="mock",
            policy=policy,
            methodology_version=METHODOLOGY_VERSION,
        ),
        sections=sections,
    )
