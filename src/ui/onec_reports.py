"""Страница готовых demo-отчётов 1С; rerun не запускает сбор."""

import asyncio
from datetime import date

import streamlit as st

from src.integrations.onec.config import OneCSettings
from src.integrations.onec.retail import RetailService
from src.reports.onec import RetailReportService
from src.ui.reports import chart_spec


def render_onec_reports(owner_id: str) -> None:
    """Открыть сохранённый снимок или явно создать/обновить mock-версию кнопкой."""
    settings = OneCSettings()
    reports = RetailReportService(RetailService(settings, owner_id))
    st.title("Отчёты розницы 1С")
    st.warning("Синтетические данные. Рабочая УНФ не подключена.")
    can_collect = settings.enabled and settings.mode == "mock"
    with st.form("onec_report_form"):
        week = st.date_input("Понедельник закрытой недели", value=date(2026, 11, 30))
        yoy = st.checkbox("Добавить прошлый год", value=True)
        collect = st.form_submit_button(
            "Сформировать отчёт 1С", disabled=not can_collect
        )
    if collect:
        try:
            report = asyncio.run(reports.create(week, include_yoy=yoy))
            st.session_state.onec_open_report = report.report_id
        except Exception:
            st.error(
                "Не удалось сформировать отчёт. Проверьте неделю, режим и хранилище."
            )
    rows = asyncio.run(reports.recent())
    if not rows:
        st.info("Сохранённых отчётов пока нет. Демо: неделя с 2026-11-30.")
        return
    labels = {
        row["id"]: f"{row['week']} · версия {row['revision']} · {row['status']}"
        for row in rows
    }
    selected = st.selectbox(
        "Версия отчёта 1С", options=list(labels), format_func=labels.get
    )
    if st.button("Открыть отчёт 1С"):
        st.session_state.onec_open_report = selected
    report_id = st.session_state.get("onec_open_report")
    report = asyncio.run(reports.get(report_id)) if report_id else None
    if report is None:
        st.info(
            "Готовый снимок не открыт. Running после перезапуска может быть прерванным."
        )
        return
    if st.button("Обновить открытый отчёт 1С", disabled=not can_collect):
        try:
            fresh = asyncio.run(
                reports.create(
                    report.summary.current.period.start,
                    include_yoy=report.include_yoy,
                    parent_id=report.report_id,
                )
            )
            st.session_state.onec_open_report = fresh.report_id
            st.rerun()
        except Exception:
            st.error("Обновление не выполнено. Старая версия сохранена.")
    st.caption(
        f"Версия {report.revision} · {report.created_at} · {report.presentation_version}"
    )
    st.markdown(report.markdown)
    for chart in report.charts:
        st.markdown(f"**{chart.title}**")
        spec = chart_spec(chart)
        if len(spec["data"]["values"]) < len(chart.points):
            st.warning(
                "Часть значений вне диапазона браузерного графика; точные значения есть в JSON."
            )
        if spec["data"]["values"]:
            st.vega_lite_chart(spec, width="stretch")
    st.download_button(
        "Скачать отчёт 1С JSON",
        report.model_dump_json(indent=2),
        file_name=f"onec-{report.report_id}.json",
        mime="application/json",
        on_click="ignore",
    )
