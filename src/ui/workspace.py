"""Основной экран рабочего профиля. Переходы не инициируют запросы к источникам."""

import asyncio

import streamlit as st

from src.chat.history import delete_dialog, open_dialog, rename_dialog
from src.chat.messages import Message, new_dialog
from src.chat.turn import Chat
from src.chat.worker import Job
from src.preferences.checks import AI, ONEC, RASK, SMTP
from src.preferences.profile import Profile
from src.preferences.setup import DEFAULTS, overview
from src.ui.preferences import preferences
from src.ui.summaries import render_summaries


def navigation(memory, busy):
    state = st.session_state
    with st.sidebar:
        st.title("Сводка")
        if st.button("Новый диалог", disabled=busy, width="stretch"):
            state.dialog = new_dialog()
            state.screen = "Чат"
        if st.button("Сводки", disabled=busy, width="stretch"):
            state.screen = "Сводки"
        if st.button("Чат", disabled=busy):
            state.screen = "Чат"
        if st.button("Настройки", disabled=busy):
            preferences()
        st.caption("Недавние диалоги")
        for item in asyncio.run(memory.list_conversations()):
            if st.button(item.title, key=item.id, disabled=busy):
                state.dialog = asyncio.run(open_dialog(memory, item.id))
                state.screen = "Чат"
        if state.dialog.messages and not busy:
            with st.expander("Управление диалогом"):
                title = st.text_input(
                    "Название",
                    state.dialog.title,
                    key="name" + state.dialog.id,
                    max_chars=200,
                )
                if st.button("Переименовать") and title.strip():
                    asyncio.run(rename_dialog(memory, state.dialog, title))
                    st.rerun()
                if st.checkbox("Удалить этот диалог") and st.button(
                    "Подтверждаю удаление"
                ):
                    asyncio.run(delete_dialog(memory, state.dialog.id, confirmed=True))
                    state.dialog = new_dialog()
                    st.rerun()


@st.fragment(run_every=0.5)
def progress():
    job = st.session_state.get("work")
    if not job:
        return
    if job.result.done():
        st.session_state.pop("work")
        if job.result.exception():
            st.session_state.notice = "Запрос прерван."
        st.rerun()
    st.info(job.status)
    if st.button("Остановить"):
        job.cancel()


def render_workspace(runtime):
    state = st.session_state
    state.setdefault("dialog", new_dialog())
    state.setdefault("screen", "Чат")
    busy = "work" in state
    navigation(runtime.memory, busy)

    def start(card=None, *, prompt=""):
        if busy:
            return
        if card:
            state.dialog = new_dialog()
            state.screen = "Чат"
            prompt = f"{card.title} · {card.dates}"
        chat = Chat(runtime, state.dialog)
        state.work = Job(lambda notify: chat.ask(prompt, notify, card=card))
        st.rerun()

    if state.screen == "Сводки":
        render_summaries(start)
        return
    st.title(state.dialog.title)
    if notice := state.pop("notice", None):
        st.warning(notice)
    if not state.dialog.messages:
        st.caption(
            "Например, «Собери сводку за прошлый месяц» или «Как изменилась выручка по каналам?»"
        )
        values = DEFAULTS | Profile().values()
        missing = [
            k for k, v in overview(values).items() if v != "Указаны" and k != SMTP
        ]
        if missing:
            st.info(
                "Настройте подключения · "
                + ", ".join(missing)
                + ". История доступна и без ключей."
            )
            if st.button("Настроить подключения"):
                preferences(missing[0])
    for n, item in enumerate(list(state.dialog.messages)):
        if not item.get("pending"):
            with st.chat_message(item["role"]):
                show_message(
                    runtime.settings,
                    Message.model_validate(item),
                    state.dialog.id + str(n),
                    busy,
                )
    if busy:
        progress()
    if prompt := st.chat_input(
        "Задайте вопрос о продажах или попросите отчёт", disabled=busy
    ):
        start(prompt=prompt)


def show_message(app, message, key, busy):
    st.markdown(message.content)

    from src.chat.documents import document_path, open_document
    from src.chat.mail import DELIVERY_TEXT, send_document
    from src.ui.assortment import render_product_action

    for warning in message.warnings:
        st.warning(warning)
    if message.failed and st.button(
        "Проверить настройки", key="fix" + key, disabled=busy
    ):
        preferences(ONEC if "1С" in message.content else AI)
    for table in message.tables:
        st.table([dict(zip(table.headers, row, strict=True)) for row in table.rows])
    for chart in message.plots:
        import pandas as pd

        st.caption(f"{chart.title} · {chart.unit}")
        frame = pd.DataFrame(chart.series).astype(float)
        if chart.forecast_label:
            st.line_chart(frame)
        else:
            st.bar_chart(frame, stack=False)
    if not message.attachment:
        if message.product_action and message.product_action.kind == "match":
            render_product_action(
                app, message.owner_report_id, message.product_action.model_dump(), key
            )
        return
    with st.container(border=True):
        st.write(message.document_name or "PDF отчёта")
        try:
            a, b, c = st.columns(3)
            if a.button("Открыть", key="open" + key):
                asyncio.run(open_document(app, message))
            b.download_button(
                "Сохранить как",
                lambda: asyncio.run(document_path(app, message)).read_bytes(),
                file_name=message.document_name or "Сводка.pdf",
                mime="application/pdf",
                key="save" + key,
                on_click="ignore",
            )
            if c.button("Отправить", key="send" + key):
                st.session_state["to" + key] = True
            if hasattr(message, "send_to") or st.session_state.get("to" + key):
                address = st.text_input(
                    "Получатель",
                    getattr(message, "send_to", "")
                    or Profile().values().get("SMTP_RECIPIENT", ""),
                    key="addr" + key,
                )
                if st.button(
                    "Подтвердить отправку PDF", key="yes" + key, disabled=busy
                ):
                    status = asyncio.run(
                        send_document(app, message, address, confirmed=True)
                    )
                    st.info(DELIVERY_TEXT[status])
        except Exception:
            st.warning("Проверьте доступность документа и настройки почты.")
