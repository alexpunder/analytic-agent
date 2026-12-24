from types import SimpleNamespace

import pytest

from src.analytics.scenarios import parse, simulate, threshold
from src.reports.assortment import Product
from src.tools.calendar import PeriodIssue


def test_forward_inverse_and_no_mutation():
    row = Product(
        channel="wb", key="a", label="A", units=10, revenue=100, cost=60, expenses=20
    )

    def request(text):
        return parse(text, SimpleNamespace(id="r"), SimpleNamespace(id="c"), [row])

    req = request("цена +20%, объем −10 %, себестоимость +1 руб, расходы +2 руб")
    before, after = simulate(req, [row], "s")
    assert before["revenue"] == row.revenue == 100
    assert (after.units, after.revenue, after.gross, after.expenses) == (9, 108, 45, 22)
    assert "8 шт" in threshold(
        request("Точка безубыточности, постоянные расходы 32 руб"), row
    )
    assert "14 ₽" in threshold(
        request("минимальная цена если снизить объем на 50%"), row
    )
    assert "30 %" in threshold(
        request("На сколько может упасть объем, если цена +20%"), row
    )
    for text in [
        "цена 30%",
        "снизить цену на -10%",
        "цена +10% и цена +20%",
        "цена +10% и акция +20%",
        "цена -110%",
    ]:
        with pytest.raises(PeriodIssue):
            simulate(request(text), [row], "s")


def test_scenario_from_chat():
    import asyncio

    from scripts.desktop_cases import synthetic
    from src.agent.runtime import create_runtime
    from src.chat.messages import new_dialog
    from src.chat.summaries import summary_cards
    from src.chat.turn import Chat

    async def run():
        with synthetic(fixed=True):
            chat = Chat(create_runtime(), new_dialog())
            await chat.ask("отчёт", card=summary_cards()[0])
            r = await chat.ask("Что если цена +10% для TEA6 на WB?")
            assert "48,40" in r.content, r.content
            r = await chat.ask("Сценарий для этого товара, цена +20%")
            assert "52,80" in r.content and "4,40" in r.content, r.content
            saved = await chat.runtime.memory.load_conversation(chat.dialog.id)
            follow = await Chat(chat.runtime, saved).ask(
                "Как изменится прибыль, если ничего больше не менять?"
            )
            assert "Условный" in follow.content and "маржа" in follow.content
            assert "не гарантирован" in follow.content and follow.evidence
            assert follow.owner_report_id == r.owner_report_id
            overview = await chat.ask("Какие три главных вывода для владельца?")
            assert "провер" in overview.content.lower()
            assert "сопоставимых каналов" in overview.content

    asyncio.run(run())
