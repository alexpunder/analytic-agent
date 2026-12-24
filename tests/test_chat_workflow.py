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


def test_chart_preserves_zero_gaps_and_forecast():
    from datetime import date
    from types import SimpleNamespace

    from src.chat.charts import forecast_chart

    day = date(2025, 12, 8)
    chart = forecast_chart(
        SimpleNamespace(
            cutoff=day,
            horizon=4,
            label="Пример",
            history={date(2025, 12, 1): 0},
            predictions={day: 12},
        )
    )
    assert chart.series["Факт"]["2025-12-01"] == "0"
    assert chart.series["Факт"]["2025-11-24"] is None
    assert chart.series[chart.forecast_label]["2025-12-08"] == "12"
    assert len(chart.series["Факт"]) == 30


@pytest.mark.anyio
async def test_history_rename_delete_and_recovery():
    from src.chat.history import delete_dialog, open_dialog, rename_dialog

    memory = create_runtime().memory
    dialog = new_dialog()
    dialog.messages = [Message(role="assistant", pending=True).saved()]
    await memory.save_conversation(dialog)
    loaded = await open_dialog(memory, dialog.id)
    assert loaded.messages[0]["failed"]
    await rename_dialog(memory, loaded, "Ноябрь")
    assert (await memory.list_conversations())[0].title == "Ноябрь"
    with pytest.raises(ValueError):
        await delete_dialog(memory, dialog.id)
    await delete_dialog(memory, dialog.id, confirmed=True)
    assert await memory.load_conversation(dialog.id) is None


@pytest.mark.anyio
async def test_mail_confirmation_and_product_dedup(monkeypatch, tmp_path):
    from email import policy
    from email.parser import BytesParser
    from unittest.mock import AsyncMock, Mock

    from src.chat.mail import mail_request, send_document
    from src.reports.owners.smtp import SmtpDelivery, SmtpSettings

    dialog = new_dialog()
    dialog.messages = [
        Message(
            role="assistant",
            owner_report_id="one",
            attachment=True,
            product_action={"kind": "pdf", "catalog_id": "c", "level": "product"},
        ).saved()
    ]
    requested = mail_request("Отправь документ на почту user@example.test", dialog)
    assert requested.send_to == "user@example.test"
    app = create_runtime().settings
    submit = Mock(return_value=SmtpDelivery("sent"))
    monkeypatch.setattr("src.chat.mail._submit", submit)
    with pytest.raises(ValueError):
        await send_document(app, requested, requested.send_to)
    submit.assert_not_called()
    file = tmp_path / "test.pdf"
    file.write_bytes(b"%PDF-sample")
    monkeypatch.setattr("src.chat.mail.document_path", AsyncMock(return_value=file))
    settings = SmtpSettings(
        _env_file=None,
        hostname="smtp.example.test",
        login="test",
        api_key="fixture",
        sender="reports@example.test",
    )
    for _ in range(2):
        assert (
            await send_document(
                app, requested, requested.send_to, confirmed=True, settings=settings
            )
            == "sent"
        )
    submit.assert_called_once()
    mail = BytesParser(policy=policy.default).parsebytes(submit.call_args.args[2])
    assert not mail.get_body(("html",)) and len(list(mail.iter_attachments())) == 1
    assert "127.0.0.1" not in mail.get_body().get_content()


def test_summary_cards_calendar():
    from datetime import date

    from src.chat.summaries import summary_cards

    cards = summary_cards(today=date(2027, 1, 1))
    assert [c.dates for c in cards] == [
        "21.12.2026 – 27.12.2026",
        "01.12.2026 – 31.12.2026",
        "01.07.2026 – 31.12.2026",
        "01.01.2026 – 31.12.2026",
    ]


def test_four_buttons_with_no_date_inputs():
    from streamlit.testing.v1 import AppTest

    app = AppTest.from_string("""
import streamlit as st
from src.ui.summaries import render_summaries
render_summaries(lambda card:st.session_state.update(chosen=card.kind))
""").run(timeout=25)
    assert not app.exception and len(app.button) == 4 and not app.date_input
    for i, kind in enumerate(("week", "month", "half_year", "year")):
        app.button[i].click().run(timeout=15)
        assert not app.exception and app.session_state.chosen == kind


@pytest.mark.anyio
async def test_missing_model_key_keeps_archive_available(monkeypatch):
    from src.chat.turn import Chat

    monkeypatch.setenv("LLM_PROVIDER", "yandex")
    monkeypatch.setenv("YANDEX_AISTUDIO_API_KEY", "")
    reply = await Chat(create_runtime(), new_dialog()).ask("Что с продажами?")
    assert reply.failed and "архив" in reply.content and ".env" not in reply.content
