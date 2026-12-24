import pytest

from src.agent.runtime import create_runtime
from src.chat.messages import Chart, Message, Table, new_dialog, visible_text


@pytest.mark.anyio
async def test_roundtrip_chat_without_model():
    runtime = create_runtime()
    dialog = new_dialog()
    dialog.messages = [
        {"role": "user", "content": "Архив"},
        Message(
            role="assistant",
            content="Итог",
            owner_report_id="sample",
            attachment=True,
            warnings=["Неполные данные"],
            tables=[Table(headers=["Товар"], rows=[["А"]])],
            plots=[
                Chart(
                    title="План",
                    unit="шт.",
                    series={"Спрос": {"пн": "12.10", "вт": None}},
                )
            ],
        ).saved(),
    ]
    await runtime.memory.save_conversation(dialog)
    restored = await runtime.memory.load_conversation(dialog.id)
    assert restored.messages == dialog.messages
    assert Message.model_validate(restored.messages[0]).tables == []
    assert (
        Message.model_validate(restored.messages[1]).plots[0].series["Спрос"]["пн"]
        == "12.10"
    )
    assert visible_text("Итог. ID: `internal`.") == "Итог."


@pytest.mark.anyio
async def test_chat_progress_cancel_and_recover(monkeypatch):
    import asyncio

    from src.chat.turn import Chat, progress, recover_interrupted

    started = asyncio.Event()

    async def stream(*args, **kwargs):
        progress.get()("Получаю данные")
        started.set()
        await asyncio.sleep(10)
        yield "Ответ"

    monkeypatch.setattr("src.chat.turn.stream_reply", stream)
    chat = Chat(create_runtime(), new_dialog())
    notices = []
    task = asyncio.create_task(chat.ask("Продажи", notices.append))
    await started.wait()
    with pytest.raises(ValueError):
        await chat.ask("Повтор")
    saved = await chat.runtime.memory.load_conversation(chat.dialog.id)
    assert recover_interrupted(saved) and not recover_interrupted(saved)
    task.cancel()
    assert (await task).failed
    assert "Получаю данные" in notices
    saved = await chat.runtime.memory.load_conversation(chat.dialog.id)
    assert "отменено" in saved.messages[-1]["content"] and not saved.history


def test_worker_cancel_without_interface():
    import asyncio
    from threading import Event

    from src.chat.worker import Job

    ready = Event()

    async def work(update):
        update("Выполняется")
        ready.set()
        await asyncio.sleep(30)

    job = Job(work)
    assert ready.wait(3) and job.status == "Выполняется"
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        job.result.result(timeout=3)
