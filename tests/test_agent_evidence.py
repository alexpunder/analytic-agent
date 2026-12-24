import asyncio

from scripts.desktop_cases import synthetic
from src.agent.runtime import create_runtime
from src.chat.history import open_dialog
from src.chat.messages import new_dialog
from src.chat.summaries import summary_cards
from src.chat.turn import Chat
from src.reports.owners.focus import last_view
from src.reports.owners.grounding import valid_choice


def test_independent_tasks_and_recommendations():
    async def run():
        with synthetic(fixed=True) as state:
            chat = Chat(create_runtime(), new_dialog())
            await chat.ask("отчёт", card=summary_cards()[0])
            r = await chat.ask(
                "Покажи пропуски и порекомендуй что проверить по выручке WB"
            )
            assert (
                "Рекомендация" in r.content
                and "Гипотеза" in r.content
                and "225" in r.content
            ), r.content
            assert len({f.get("tool") for f in r.evidence if f.get("tool")}) == 2
            view = last_view(chat.dialog.history)
            assert not valid_choice(view, '{"fact_ids":["unrelated"]}')
            assert not valid_choice(view, '{"fact_ids":[],"amount":9999}')
            assert valid_choice(view, '{"fact_ids":["recommend_next_step-1"]}')
            for query in (
                "Выручка по каналам",
                "Хватит ли запасов TEA2 на WB",
                "ABC WB",
                "Что если второй товар подорожает?",
                "Сценарий TEA5 WB цена +5%",
            ):
                await chat.ask(query)
            chat.dialog = await open_dialog(chat.runtime.memory, chat.dialog.id)
            r = await chat.ask("Сценарий для этого товара, цена +10%")
            assert "предыдущему варианту" in r.content and state.collections == 1, (
                r.content
            )

    asyncio.run(run())


def test_cancelled_turn_preserves_previous_report(monkeypatch):
    async def cancel(*args, **kwargs):
        raise asyncio.CancelledError
        yield ""

    monkeypatch.setattr("src.chat.turn.stream_reply", cancel)

    async def run():
        with synthetic(fixed=True) as state:
            chat = Chat(create_runtime(), new_dialog())
            a = await chat.ask("отчёт", card=summary_cards()[0])
            size = len(chat.dialog.history)
            r = await chat.ask("Покажи выручку")
            assert r.failed and "отменено" in r.content
            saved = await open_dialog(chat.runtime.memory, chat.dialog.id)
            assert (
                len(saved.history) == size
                and saved.messages[-3]["owner_report_id"] == a.owner_report_id
            )
            assert state.collections == 1

    asyncio.run(run())
