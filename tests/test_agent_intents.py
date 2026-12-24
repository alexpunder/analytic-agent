from datetime import date

import pytest

from src.chat.intents import PeriodIssue, understand
from src.reports.owners.periods import turn_day


def test_task_boundaries():
    token = turn_day.set(date(2026, 12, 24))
    try:
        job = understand(
            "Покажи ноябрь, точнее сравни маржу ВБ за сентябрь 2026 и октябрь 2026"
        )
        assert (
            job.channel == "wb"
            and job.reference.start.month == 10
            and job.metrics == ("margin_percent",)
        )
        with pytest.raises(PeriodIssue):
            job.check_request(job.reference.request)
        with pytest.raises(PeriodIssue):
            job.check_request(job.period.request, refresh=True)
        for text in (
            "отчёт вчера",
            "сводка за квартал",
            "продажи Lamoda",
            "обнови отчёт без обновления",
        ):
            with pytest.raises(PeriodIssue):
                understand(text)
        job = understand("Рассчитай прогноз TEA6 для озона и план выпуска")
        assert (
            job.article == "TEA6"
            and job.channel == "ozon"
            and {"plan", "forecast"} <= set(job.actions)
        )
    finally:
        turn_day.reset(token)
