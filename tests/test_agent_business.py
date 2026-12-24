import asyncio
from datetime import date, timedelta
from decimal import Decimal

from scripts.desktop_cases import synthetic
from src.agent.runtime import create_runtime
from src.analytics.business import xyz
from src.chat.messages import new_dialog
from src.chat.summaries import summary_cards
from src.chat.turn import Chat


def test_full_assortment_and_quality():
    async def run():
        with synthetic(fixed=True):
            chat = Chat(create_runtime(), new_dialog())
            await chat.ask("отчёт", card=summary_cards()[0])
            r = await chat.ask("ABC и концентрация топ-3 WB")
            assert (
                "224" in r.content and "TEA6" in r.content and "TEA3" not in r.content
            ), r.content
            r = await chat.ask("Хватит ли запаса на второй товар?")
            assert "остатка" in r.content, r.content
            r = await chat.ask("Какие пропуски?")
            assert "14.12.2026" in r.content
            r = await chat.ask("Покажи выручку по каналам WB и Ozon")
            assert "100" in r.content and "200" in r.content, r.content

    asyncio.run(run())


def test_no_xyz_if_unknown_week():
    data = {date(2026, 1, 5) + timedelta(weeks=i): Decimal(5) for i in range(13)}
    assert xyz(data) == "X"
    data.pop(date(2026, 1, 12))
    assert xyz(data) is None
