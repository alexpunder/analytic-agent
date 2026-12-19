"""Общий вызов недельной задачи из чата, MCP и карточки."""

from datetime import datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from src.reports.owners.base import Date
from src.reports.owners.constants import TIMEZONE
from src.reports.owners.mock import load_fixture
from src.reports.owners.models import OwnerReportRequest
from src.reports.owners.scenarios import OwnerReportInvocation
from src.reports.owners.service import OwnerReportService
from src.reports.owners.store import OwnerReportRun

PeriodChoice = Literal["demo", "last_closed"]


def weekly_request(
    *, week_start: Date | None, period: PeriodChoice | None, include_yoy: bool
) -> OwnerReportRequest:
    """Разрешить один выбор недели. Относительные даты считаются по Москве."""
    if (week_start is None) == (period is None):
        raise ValueError(
            "Укажите понедельник недели или выберите демонстрационную неделю"
        )
    if period == "demo":
        week_start = load_fixture().anchor
    elif period == "last_closed":
        today = datetime.now(ZoneInfo(TIMEZONE)).date()
        week_start = today - timedelta(days=today.weekday() + 7)
    return OwnerReportRequest(week_start=week_start, include_yoy=include_yoy)


async def invoke_owner_report(
    service: OwnerReportService,
    invocation: OwnerReportInvocation,
    *,
    wait_seconds: float = 0,
) -> OwnerReportRun:
    """Запустить проверенную задачу weekly и вернуть её ID и состояние."""
    return await service.start(invocation.parameters, wait_seconds=wait_seconds)
