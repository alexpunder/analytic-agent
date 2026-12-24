"""Карточки регулярных отчётов. Дата одна для подписи и команды."""

from dataclasses import dataclass
from datetime import date, timedelta

from src.reports.owners.models import OwnerReportRequest
from src.reports.owners.periods import Kind, Request, moscow_today, report_request


@dataclass(frozen=True)
class Card:
    kind: Kind
    title: str
    dates: str
    request: Request


def summary_cards(*, today: date | None = None, available: date | None = None):
    today = today or moscow_today()
    cards = []
    for kind, name in (
        ("week", "Неделя"),
        ("month", "Месяц"),
        ("half_year", "Полугодие"),
        ("year", "Год"),
    ):
        req = report_request(kind, period="last_closed", today=today)
        if isinstance(req, OwnerReportRequest):
            start = req.week_start
            end = start + timedelta(days=6)
        else:
            start, end = req.month_start, req.through
            if available and start <= available < end:
                req = report_request(
                    kind, period="last_closed", today=today, available=available
                )
                end = req.through
        cards.append(Card(kind, name, f"{start:%d.%m.%Y} – {end:%d.%m.%Y}", req))
    return cards
