"""Отображение сохранённых JSON-снимков в сообщении; никаких запросов к источникам."""

import streamlit as st
from pydantic import ValidationError

from src.reports.chat_charts import ChatChart
from src.ui.charts import render_chart


def render_chat_charts(payloads: list, *, key_prefix: str, notes=()) -> None:
    """Восстановить до трёх графиков; ключ префикса включает диалог и сообщение."""
    if not isinstance(payloads, list):
        st.warning("Сохранённые графики недоступны. Текст сообщения сохранён.")
        return
    seen = set()
    for raw in payloads[:3]:
        try:
            card = ChatChart.model_validate(raw)
        except (ValidationError, TypeError):
            st.warning("Сохранённый график недоступен. Текст сообщения сохранён.")
            continue
        if card.chart_id in seen:
            continue
        seen.add(card.chart_id)
        if card.mode == "mock":
            st.warning("График построен по демонстрационным данным.")
        if card.status != "complete":
            st.warning(
                "Данные неполные: неподтверждённые точки не показаны. Пропуски не означают ноль."
            )
        st.caption(
            f"{card.source} · {card.period.start:%d.%m.%Y} — {card.period.end:%d.%m.%Y}"
        )
        render_chart(
            card.chart, key=f"{key_prefix}-{card.chart_id}", horizontal=card.horizontal
        )
        with st.expander("Источник графика", expanded=False):
            st.text(
                f"Источник: {card.source_id}; методика: {card.methodology_version}; режим: {card.mode}"
            )
            for name, value in card.source_refs.items():
                st.text(f"{name}: {value}")
            for warning in card.warnings:
                st.text(warning)
    if isinstance(notes, (list, tuple)):
        for note in notes[:4]:
            st.text(str(note)[:500])
