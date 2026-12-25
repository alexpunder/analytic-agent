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


@pytest.mark.parametrize(
    "query,expected",
    [
        ("на первую неделю июня", "01.06.2026–07.06.2026"),
        ("за 1-ю неделю июня 2026 года", "01.06.2026–07.06.2026"),
        ("первая неделя в июле", "06.07.2026–12.07.2026"),
        ("на вторую неделю мая", "11.05.2026–17.05.2026"),
        ("в третью неделю января 2025", "20.01.2025–26.01.2025"),
        ("четвёртая неделя февраля 2024", "26.02.2024–03.03.2024"),
        ("пятая неделя июня 2026", "29.06.2026–05.07.2026"),
        ("последняя полная неделя июня 2026", "22.06.2026–28.06.2026"),
        ("последнюю неделю декабря 2025", "29.12.2025–04.01.2026"),
    ],
)
def test_week_of_named_month(query, expected):
    from src.tools.calendar import parse_period

    span = parse_period(query, today=date(2026, 12, 24))
    assert span.kind == "week" and span.label == expected


@pytest.mark.parametrize(
    "query",
    [
        "на неделю июня",
        "пятая неделя февраля 2026",
        "пятая полная неделя июня",
        "последняя неделя декабря 2026",
        "в первую неделю января 2027",
        "первая неделя июня или вторая неделя июля",
    ],
)
def test_invalid_week_never_becomes_a_month(query):
    from src.tools.calendar import PeriodIssue, parse_period

    with pytest.raises(PeriodIssue):
        parse_period(query, today=date(2026, 12, 24))


def test_calendar_contract_in_registry():
    from src.agent.runtime import create_runtime
    from src.tools.working_owners import working_chat_tools

    tools = working_chat_tools(create_runtime()).agent_tools()
    period = next(t for t in tools if t.name == "resolve_period")
    assert "понедельникам" in period.description
    schema = period.function_schema.json_schema
    assert schema["required"] == ["query"]
    assert schema["properties"]["query"]["type"] == "string"
