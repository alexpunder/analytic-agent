"""Управление сохранёнными диалогами и явное редактирование фактов."""

import asyncio
import sqlite3
from uuid import uuid4

import streamlit as st
from pydantic import ValidationError

from src.memory.models import Conversation, MemoryFact
from src.memory.store import MemoryStore

STORAGE_ERRORS = (OSError, sqlite3.Error, ValueError, RuntimeError)


def open_conversation(memory: MemoryStore, conversation_id: str) -> None:
    try:
        conversation = asyncio.run(memory.load_conversation(conversation_id))
        if conversation is None:
            st.warning("Диалог не найден.")
            return
        st.session_state.conversation_id = conversation.id
        st.session_state.messages = conversation.messages
        st.session_state.model_history = conversation.history
    except STORAGE_ERRORS:
        st.error("Не удалось прочитать диалог из локальной памяти.")


def save_conversation(memory: MemoryStore) -> None:
    messages = st.session_state.messages
    title = next(
        (message["content"][:80] for message in messages if message["role"] == "user"),
        "Диалог",
    )
    try:
        asyncio.run(
            memory.save_conversation(
                Conversation(
                    id=st.session_state.conversation_id,
                    title=title,
                    messages=messages,
                    history=st.session_state.model_history,
                )
            )
        )
    except STORAGE_ERRORS:
        st.warning("Диалог не удалось сохранить на диск; сообщения остаются в сессии.")


def delete_conversation(memory: MemoryStore, conversation_id: str) -> None:
    try:
        asyncio.run(memory.delete_conversation(conversation_id))
    except STORAGE_ERRORS:
        st.error("Не удалось удалить диалог.")
        return
    st.session_state.saved_conversation = None
    if st.session_state.conversation_id == conversation_id:
        st.session_state.messages = []
        st.session_state.model_history = []
        st.session_state.conversation_id = str(uuid4())


def render_memory_controls(memory: MemoryStore) -> None:
    try:
        conversations = asyncio.run(memory.list_conversations())
        facts = asyncio.run(memory.search_facts(limit=50))
    except STORAGE_ERRORS:
        st.warning("Локальная память недоступна. Чат продолжает работать в сессии.")
        return

    with st.expander("Сохранённые диалоги"):
        titles = {item.id: item.title for item in conversations}
        choice = st.selectbox(
            "Диалог",
            [None, *titles],
            format_func=lambda key: titles.get(key, "Выберите диалог"),
            key="saved_conversation",
        )
        st.button(
            "Открыть диалог",
            disabled=choice is None,
            on_click=open_conversation,
            args=(memory, choice),
            key="open_conversation",
        )
        st.button(
            "Удалить диалог",
            disabled=choice is None,
            on_click=delete_conversation,
            args=(memory, choice),
            key="delete_conversation",
        )
        st.caption(
            "Показаны последние 30 диалогов. Открытие не отправляет запрос модели."
        )

    with st.expander("Долговременная память"):
        st.caption(
            "Сохраняйте устойчивые факты и предпочтения. Агент читает их по запросу."
        )
        with st.form("save_memory", clear_on_submit=True):
            namespace = st.text_input("Раздел", value="preferences", max_chars=100)
            key = st.text_input("Название факта", max_chars=100)
            value = st.text_area("Что запомнить", max_chars=2000)
            submitted = st.form_submit_button("Запомнить")
        if submitted:
            try:
                fact = MemoryFact(
                    namespace=namespace, key=key, value=value, source="user:streamlit"
                )
                asyncio.run(memory.save_fact(fact))
            except ValidationError:
                st.error("Заполните раздел, название и содержание факта.")
            except STORAGE_ERRORS:
                st.error("Не удалось сохранить факт.")
            else:
                st.rerun()

        if facts:
            selected = st.selectbox(
                "Записи памяти (до 50 последних)",
                range(len(facts)),
                format_func=lambda index: (
                    f"{facts[index].namespace} / {facts[index].key}"
                ),
            )
            fact = facts[selected]
            st.write(fact.value)
            st.caption(
                f"Источник: {fact.source}; обновлено: {fact.updated_at:%Y-%m-%d}"
            )
            if st.button("Удалить запись", key="delete_memory"):
                try:
                    asyncio.run(memory.delete_fact(fact.namespace, fact.key))
                except STORAGE_ERRORS:
                    st.error("Не удалось удалить факт.")
                else:
                    st.rerun()
