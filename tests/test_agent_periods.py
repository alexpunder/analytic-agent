from datetime import date

import pytest

from src.reports.owners.periods import report_request


@pytest.mark.parametrize(
    "kind,today,start,end",
    [
        ("week", "2021-01-04", "2020-12-28", None),
        ("week", "2026-12-24", "2026-12-14", None),
        ("month", "2024-03-01", "2024-02-01", "2024-02-29"),
        ("half_year", "2026-07-01", "2026-01-01", "2026-06-30"),
        ("half_year", "2027-01-01", "2026-07-01", "2026-12-31"),
        ("year", "2027-01-01", "2026-01-01", "2026-12-31"),
    ],
)
def test_last_closed(kind, today, start, end):
    req = report_request(kind, period="last_closed", today=date.fromisoformat(today))
    if end:
        assert (req.month_start, req.through) == (
            date.fromisoformat(start),
            date.fromisoformat(end),
        )
    else:
        assert req.week_start == date.fromisoformat(start)


def test_cutoff_and_incomplete():
    today = date(2026, 12, 24)
    cutoff = date(2026, 12, 22)
    for kind in ("month", "half_year", "year"):
        req = report_request(kind, period="current", available=cutoff, today=today)
        assert req.through == cutoff
    for args in [
        {"kind": "month", "period": "current", "today": date(2026, 1, 1)},
        {"kind": "month", "period": "current", "through": today},
        {"kind": "week", "start": date(2026, 12, 21)},
        {"kind": "week", "period": "current"},
        {"kind": "year", "start": date(2026, 7, 1)},
        {"kind": "half_year", "start": cutoff, "period": "current"},
        {"kind": "week"},
    ]:
        with pytest.raises(ValueError):
            report_request(**({"today": today} | args))


@pytest.mark.parametrize(
    "query,expected",
    [
        ("Собери сводку за прошлую неделю", "14.12.2026–20.12.2026"),
        ("позапрошлая неделя", "07.12.2026–13.12.2026"),
        ("первое полугодие 2025 года", "01.01.2025–30.06.2025"),
        ("с начала текущего месяца по вчера", "01.12.2026–23.12.2026"),
        ("за прошлый год", "01.01.2025–31.12.2025"),
        ("в ноябре", "01.11.2026–30.11.2026"),
        ("за февраль 2024", "01.02.2024–29.02.2024"),
        ("за 14.12.2026–20.12.2026", "14.12.2026–20.12.2026"),
    ],
)
def test_named_period(query, expected):
    from src.tools.calendar import parse_period

    assert parse_period(query, today=date(2026, 12, 24)).label == expected


@pytest.mark.parametrize(
    "query",
    [
        "за вчера",
        "за последние 7 дней",
        "с понедельника",
        "за текущую неделю",
        "за 06.12.2026–14.12.2026",
        "за 12 декабря",
        "прошлый месяц или прошлая неделя",
    ],
)
def test_period_rejected(query):
    from src.tools.calendar import PeriodIssue, parse_period

    with pytest.raises(PeriodIssue):
        parse_period(query, today=date(2026, 12, 24))


@pytest.mark.parametrize(
    "base",
    [
        "с аналогичной неделей прошлого года",
        "за тот же период предыдущего года",
        "к соответствующему периоду прошлого года",
    ],
)
def test_reference_does_not_change_active_period(base):
    from src.chat.intents import understand
    from src.tools.calendar import PeriodIssue, parse_period

    active = parse_period("за 14.12.2026–20.12.2026", today=date(2026, 12, 24))
    question = "Сравни выручку " + base
    with pytest.raises(PeriodIssue):
        understand(question)
    result = understand(question, active)
    assert result.period is None and result.reference is None
    assert result.baseline == "year_ago"


def test_explicit_report_wins_over_comparison_reference():
    from src.chat.intents import understand
    from src.reports.owners.periods import turn_day

    token = turn_day.set(date(2026, 12, 24))
    try:
        i = understand(
            "Сравни выручку за ноябрь 2026 с аналогичным месяцем прошлого года"
        )
        assert i.period.kind == "month" and i.period.start == date(2026, 11, 1)
        assert i.baseline == "year_ago"
        assert understand("Выручка за прошлый год").period.kind == "year"
    finally:
        turn_day.reset(token)
