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


def test_forecast_window_and_meaning():
    from datetime import date, timedelta
    from decimal import Decimal
    from types import SimpleNamespace

    import pytest

    from src.reports.forecast_review import forecast_detail, requested_weeks
    from src.tools.calendar import PeriodIssue

    start = date(2026, 1, 5)
    assert requested_weeks("с 5 по 9 неделю", 26) == (5, 6, 7, 8, 9)
    assert requested_weeks("13-ю неделю", 26) == (13,)
    assert requested_weeks("прогноз по неделям", 26) == tuple(range(1, 27))
    with pytest.raises(PeriodIssue):
        requested_weeks("27-ю неделю", 26)
    p = SimpleNamespace(
        label="Test",
        horizon=26,
        history={},
        cutoff=start,
        method="last_week",
        issues=(),
        scores=(),
        predictions={start + timedelta(weeks=j): Decimal(j) for j in range(26)},
    )
    lines = forecast_detail(
        p, "Что означает WAPE и есть ли гарантия на последнюю неделю?"
    )
    assert "25 шт." in lines[0]
    assert "не гарантирует" in lines[1] and "абсолютных ошибок" in lines[2]


def test_materials_distinguish_purchase_and_need():
    from datetime import date
    from decimal import Decimal as D
    from types import SimpleNamespace as Record

    from src.reports.production_plan import material_balance

    plan = Record(
        items={
            "mat": Record(unit="г", label="Сырьё"),
            "product": Record(label="Изделие"),
        }
    )
    row = Record(
        key="mat",
        week=date(2026, 1, 5),
        demand=D(100),
        opening=D(20),
        receipts=D(10),
        shortage=D(70),
        quantity=D(75),
        order_by=None,
        issues=[],
        timing=None,
        requirements=[Record(parent="product", quantity=D(100))],
    )
    line = material_balance(plan, row)
    assert all(
        v in line
        for v in (
            "Изделие",
            "потребность 100 г",
            "начало 20 г",
            "поступления 10 г",
            "дефицит 70 г",
            "партии 75 г",
        )
    )
    row.opening = None
    assert "начало нет данных" in material_balance(plan, row)


def test_timing_isolated_and_accumulated(monkeypatch):
    from src.core import timing

    clock = iter([10, 10.5, 11, 11.1])
    monkeypatch.setattr(timing, "perf_counter", lambda: next(clock))
    times = {}
    token = timing.elapsed.set(times)
    try:
        for _ in range(2):
            with timing.duration("tools"):
                pass
    finally:
        timing.elapsed.reset(token)
    assert times == {"tools": 600} and timing.elapsed.get() is None


def test_comparison_before_advice_and_explicit_channel():
    from src.chat.intents import understand
    from src.tools.analysis import tasks

    assert tasks(understand("Сопоставь маржу WB и порекомендуй что проверить")) == [
        "measure_performance",
        "recommend_next_step",
    ]
    assert tasks(understand("Оборот по каналам Ozon год к году")) == [
        "measure_performance"
    ]
    assert tasks(understand("Покажи вклад каждого канала в изменение выручки")) == []


def test_partial_company_does_not_replace_total_or_other_channel():
    import asyncio

    from scripts.desktop_cases import synthetic
    from src.agent.runtime import create_runtime
    from src.chat.messages import new_dialog
    from src.chat.summaries import summary_cards
    from src.chat.turn import Chat

    async def run():
        with synthetic(fixed=True):
            chat = Chat(create_runtime(), new_dialog())
            await chat.ask("Неделя", card=summary_cards()[0])
            from src.chat.actions import archive
            from src.reports.owners.discussion import snapshot_facts

            report = await archive(chat.runtime.settings).get(
                chat.dialog.messages[-1]["owner_report_id"]
            )
            view = snapshot_facts(report, None, "revenue", "")
            assert view.facts[0].source_refs == (report.id,)
            assert "нет данных" in view.facts[0].text
            result = await chat.ask("Какая выручка в этой версии?")
            text = result.content.replace("\xa0", " ")
            assert "Компания · Выручка — нет данных" in text
            assert "только по доступным каналам — 300 ₽" in text
            assert "Учтены Wildberries, Ozon" in text
            assert "Нет сопоставимых сумм" in text
            channel = await chat.ask("Покажи выручку WB в рублях")
            assert "только по доступным каналам" not in channel.content
            assert "200 ₽" in channel.content.replace("\xa0", " ")
            assert not result.model_usage and not channel.model_usage

    asyncio.run(run())
