"""Страница готовых demo-отчётов 1С; rerun не запускает сбор."""

import asyncio
import sqlite3
from datetime import date

import streamlit as st

from src.analytics.wb_weekly import MOSCOW
from src.integrations.onec.config import OneCSettings
from src.integrations.onec.retail import RetailService
from src.memory.store import MemoryStore
from src.reports.onec import RetailReportService, retail_breakdown_charts
from src.reports.onec_odata import ODataWeekReports, ODataWeekResult, render_odata_week
from src.ui.charts import render_chart, render_metric, unit_label
from src.ui.owner_reports import open_owner_report


def open_odata_report(report_id: str) -> None:
    """Перейти из ответа чата в готовый отчёт розницы."""
    st.session_state.requested_section = "Отчёты 1С"
    st.session_state.onec_report_source = "Рабочая УНФ · пилот OData"
    st.session_state.onec_odata_report_selection = report_id


def render_onec_reports(memory: MemoryStore) -> None:
    """Открыть сохранённый отчёт выбранного источника."""
    st.title("Отчёты розницы 1С")
    source = st.radio(
        "Источник",
        ["Демонстрационные данные", "Рабочая УНФ · пилот OData"],
        key="onec_report_source",
        horizontal=True,
    )
    if source == "Рабочая УНФ · пилот OData":
        _render_odata_reports(ODataWeekReports(memory.database, memory.owner_id))
    else:
        _render_demo_reports(memory.owner_id)


def _render_odata_reports(reports: ODataWeekReports) -> None:
    try:
        rows = list(asyncio.run(reports.recent()))
        selected = st.session_state.get("onec_odata_report_selection")
        if selected and all(report.report_id != selected for report in rows):
            older = asyncio.run(reports.get(selected))
            if older is not None:
                rows.insert(0, older)
            else:
                st.session_state.pop("onec_odata_report_selection", None)
                st.warning("Выбранный отчёт недоступен.")
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        st.error("Не удалось прочитать локальные отчёты OData.")
        return
    if not rows:
        st.info("Соберите пилот розницы за разрешённую неделю через чат.")
        return
    by_id = {report.report_id: report for report in rows}

    def label(report_id: str) -> str:
        row = by_id[report_id]
        created = row.created_at.astimezone(MOSCOW)
        return f"Неделя с {row.audit.week_start:%d.%m.%Y} · сбор {created:%d.%m.%Y %H:%M:%S}"

    report_id = st.selectbox(
        "Пилотный отчёт",
        list(by_id),
        format_func=label,
        key="onec_odata_report_selection",
    )
    report = by_id[report_id]
    text, _ = render_odata_week(ODataWeekResult(report=report))
    st.markdown(text)
    st.caption(f"Снимок {report.report_id}")
    st.button(
        "Открыть в отчёте ЛПР", on_click=open_owner_report, args=(report.report_id,)
    )


def _render_demo_reports(owner_id: str) -> None:
    settings = OneCSettings()
    reports = RetailReportService(RetailService(settings, owner_id))
    st.warning("Демонстрационные показатели рассчитаны по синтетическим данным.")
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
    statuses = {
        "ready": "готов",
        "running": "сбор не завершён",
        "failed": "ошибка сбора",
    }
    labels = {
        row[
            "id"
        ]: f"{row['week']} · версия {row['revision']} · {statuses.get(row['status'], row['status'])}"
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
        f"Версия {report.revision} · сформировано {report.created_at.astimezone(MOSCOW):%d.%m.%Y %H:%M} (Москва)"
    )
    if report.summary.current.status != "complete":
        st.warning("Данные неполные или недоступны. Пропуски не означают ноль.")
    columns = st.columns(4)
    for column, key in zip(
        columns,
        ("revenue", "sale_checks", "average_check", "items_per_check"),
        strict=True,
    ):
        with column:
            point = report.summary.current.metrics[key]
            value = point.value if report.summary.current.status == "complete" else None
            render_metric(
                point.title,
                value,
                unit_label(point.unit),
                report.summary.wow.get(key, {}).get("percent"),
            )
    with st.expander("Сводка и пояснения", expanded=False):
        st.markdown(report.markdown)
    st.subheader("Динамика показателей")
    if not report.charts:
        st.info("Подтверждённых точек для графиков нет.")
    for index, chart in enumerate(report.charts):
        render_chart(chart, key=f"onec-{report.report_id}-chart-{index}")
    for index, chart in enumerate(retail_breakdown_charts(report.summary)):
        render_chart(
            chart, key=f"onec-{report.report_id}-breakdown-{index}", horizontal=True
        )
    with st.expander("Источники и методика", expanded=False):
        st.text(
            f"Отчёт: {report.report_id}; исходная версия: {report.parent_id or 'нет'}"
        )
        st.text(
            f"Методика: {report.summary.methodology_version}; представление: {report.presentation_version}"
        )
        for label, week in (
            ("Текущая неделя", report.summary.current),
            ("Предыдущая неделя", report.summary.previous),
            ("Прошлый год", report.summary.year_ago),
        ):
            if week:
                st.text(f"{label}: {week.source_id}; полнота: {week.status}")
    st.download_button(
        "Скачать отчёт 1С JSON",
        report.model_dump_json(indent=2),
        file_name=f"onec-{report.report_id}.json",
        mime="application/json",
        on_click="ignore",
    )
