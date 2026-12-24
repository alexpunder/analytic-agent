from scripts.agent_field_cases import protocol
from scripts.agent_unseen import unseen


def test_new_scenarios_are_separate_and_have_parents():
    new = list(unseen())
    fixed = {c.key for c in protocol()}
    assert len({c.key for c in new}) == len(new) == 30
    assert all(
        c.parent in fixed and c.key not in fixed and isinstance(c.expect, tuple)
        for c in new
    )


def test_calendar_and_delivery():
    from datetime import date

    import pytest

    from src.chat.intents import understand
    from src.tools.calendar import PeriodIssue, parse_period

    now = date(2026, 12, 24)
    week = parse_period("с 30 ноября по 6 декабря 2026 года", today=now)
    assert week.start == date(2026, 11, 30) and week.end == date(2026, 12, 6)
    assert parse_period("29 декабря — 4 января 2026", today=now).start.year == 2025
    with pytest.raises(PeriodIssue):
        parse_period("с 31 ноября по 6 декабря 2026", today=now)
    with pytest.raises(PeriodIssue):
        understand("за эту неделю отчёта")
    assert understand("за эту неделю отчёта", week).period is None
    assert understand("Покажи PDF, файл не нужен").delivery == "text"
    assert understand("Сколько отработано часов по табелю?").metrics == (
        "recorded_hours",
    )
    assert understand("Прибыль после расходов площадки Ozon").metrics == (
        "operating_profit",
    )
    assert understand("заказы WB в штуках").metrics == ("orders_units",)
    assert understand("валовая маржа в рублях").metrics == ("gross_margin",)


def test_restored_selection_cannot_cross_versions():
    from src.chat.intents import understand
    from src.chat.messages import Message
    from src.chat.selection import bind, capture

    msg = Message(
        role="assistant",
        owner_report_id="v",
        selection={
            "catalog": "c",
            "scenario": "s",
            "channel": "wb",
            "rows": [{"uid": "u", "article": "T5", "channel": "wb"}],
        },
    )
    mid = Message(role="assistant", owner_report_id="v")
    capture(
        mid, None, understand("Почему данные частичные?"), ("v",), [], [msg.saved()]
    )
    history = [msg.saved(), mid.saved()]
    question = understand("А какая у него маржинальность?")
    assert bind(question, history, ("v",)).uid == "u"
    assert bind(
        understand("Если ничего больше не менять?"), history, ("v",)
    ).revisit_scenario
    assert not bind(question, history, ("v2",)).uid
    assert not bind(question, [*history, {"owner_report_id": "v2"}], ("v",)).uid


def test_checked_metric_requires_source_period_and_consistent_value():
    from types import SimpleNamespace as Record

    import pytest

    from src.chat.intents import understand
    from src.chat.requirements import AnswerRequirements
    from src.reports.owners.constants import METRIC_SPECS
    from src.tools.calendar import PeriodIssue

    values = []
    report = Record(
        id="a",
        context=Record(periods=Record(current="week")),
        sections=[Record(metric_series=lambda: values)],
        sources=[Record(id="src")],
    )
    job = AnswerRequirements.from_intent(
        report, understand("Покажи выручку по всем семи каналам")
    )
    assert len(job.slots) == 7

    def add(amount, source="src", period="week"):
        values.append(
            Record(
                current=Record(
                    definition_id="revenue",
                    period=period,
                    unit=METRIC_SPECS["revenue"][1],
                    value=amount,
                    currency="rub",
                    source_refs=(source,),
                    channel="wb",
                    dimension=None,
                    id="a",
                )
            )
        )

    add(127, period="old")
    add(2, source="unknown")
    assert job.validate(report).status == "absent"
    add(0)
    assert job.validate(report).status == "partial"
    add(28)
    assert job.validate(report).status == "conflict"
    assert all(s is None for _, s in job.validate(report).rows)
    report.id = "b"
    with pytest.raises(PeriodIssue):
        job.validate(report)


def test_store_change_direction_is_not_a_bullet_or_zero():
    from src.reports.owners.comparison import directed, no_match

    assert [v for v in [2, -1, 0] if directed(v, "down")] == [-1]
    assert [v for v in [2, -1, 0] if directed(v, "up")] == [2]
    assert "снижения выручки нет" in no_match("магазинов", "down")
