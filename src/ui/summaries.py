"""Быстрый доступ к сводкам без формы выбора дат."""

import streamlit as st

from src.chat.summaries import summary_cards
from src.integrations.onec.odata import ODataSettings


def render_summaries(start):
    st.title("Сводки")
    st.caption(
        "Последние завершённые периоды. Текущий или другой период можно запросить в чате."
    )
    onec = ODataSettings()
    for i, card in enumerate(
        summary_cards(available=onec.report_through if onec.enabled else None)
    ):
        if not i % 2:
            columns = st.columns(2)
        with columns[i % 2].container(border=True):
            st.subheader(card.title)
            st.write(card.dates)
            if st.button("Получить отчёт", key="summary-" + card.kind, width="stretch"):
                start(card)
