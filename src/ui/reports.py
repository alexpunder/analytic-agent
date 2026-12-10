"""Streamlit-представление сохранённого WB-отчёта; сбор только по кнопке."""

import asyncio
import math
from datetime import datetime, timedelta

import streamlit as st

from src.analytics.wb_weekly import MOSCOW
from src.integrations.wildberries.config import WBSettings
from src.integrations.wildberries.service import WBService
from src.integrations.wildberries.summary import WBWeeklySummaryService
from src.reports.store import WBReportStore
from src.reports.wb import WBReport, WBReportService


def chart_spec(chart) -> dict:
    """Преобразовать точные точки в браузерные координаты, сохранив точный tooltip.

    Здесь float используется только для отображения. Значения вне безопасного
    диапазона JavaScript исключаются; исходные Decimal и таблицы не изменяются.
    Спецификация задаётся кодом: модель не управляет URL, выражениями и скриптами.
    """
    values = []
    for point in chart.points:
        value = float(point.value)
        if math.isfinite(value) and abs(value) <= 2**53 - 1:
            values.append(
                {
                    "label": point.label,
                    "period": point.period,
                    "value": value,
                    "exact": point.exact,
                }
            )
    return {
        "data": {"values": values},
        "mark": "bar",
        "encoding": {
            "x": {
                "field": "label",
                "type": "nominal",
                "title": "Показатель / товар",
                "sort": None,
            },
            "xOffset": {"field": "period"},
            "y": {
                "field": "value",
                "type": "quantitative",
                "title": f"{'Сумма' if chart.unit == 'money' else 'Количество'} · {chart.currency or 'шт.'}",
                "scale": {"zero": True},
            },
            "color": {"field": "period", "type": "nominal", "title": "Период"},
            "tooltip": [
                {"field": "label", "title": "Показатель"},
                {"field": "period", "title": "Период"},
                {"field": "exact", "title": "Точное значение"},
            ],
        },
    }


def render_report(report: WBReport) -> None:
    """Показать готовый снимок без пересчёта и вызовов источников/модели."""
    st.subheader(
        f"WB: {report.summary.period.start:%d.%m.%Y} — {report.summary.period.end:%d.%m.%Y}"
    )
    st.caption(
        f"Версия {report.revision} · сформировано {report.created_at.astimezone(MOSCOW):%d.%m.%Y %H:%M} (Москва)"
    )
    if report.summary.mode == "mock":
        st.warning(
            "Демонстрационные синтетические данные. Это не показатели вашего кабинета."
        )
    if report.summary.status != "complete":
        st.warning("Данные отчёта неполные или недоступны. Пропуски не означают ноль.")
    st.markdown(report.markdown)
    st.subheader("Графики")
    st.caption(
        "Только подтверждённые точки. Визуализация округляет координаты; точные значения доступны в таблицах и подсказках."
    )
    if not report.charts:
        st.info("Подтверждённых значений для графиков нет.")
    for index, chart in enumerate(report.charts):
        st.markdown(
            f"**{chart.title}**" + (f" · {chart.currency}" if chart.currency else "")
        )
        spec = chart_spec(chart)
        if len(spec["data"]["values"]) < len(chart.points):
            st.warning(
                "Часть значений вне диапазона браузерного графика; используйте таблицу."
            )
        if spec["data"]["values"]:
            st.vega_lite_chart(
                spec, width="stretch", key=f"{report.report_id}-chart-{index}"
            )
    with st.expander("Источники, методика и ограничения"):
        st.text(
            f"Отчёт: {report.report_id}; исходная версия: {report.parent_id or 'нет'}"
        )
        st.text(
            f"Методика: {report.summary.methodology_version}; представление: {report.presentation_version}; схема: {report.schema_version}"
        )
        st.text(
            f"Кабинет: {report.summary.account_id}; режим: {report.summary.mode}; статус данных: {report.summary.status}"
        )
        for source in report.summary.source_details:
            st.text(
                f"{source.kind}: {source.run_id}; начало загрузки {source.retrieved_at}; статус {source.status}; причина {source.reason or 'нет'}"
            )
        for text in dict.fromkeys(
            [
                *report.limitations,
                *report.summary.warnings,
                *[w for p in report.products for w in p.warnings],
            ]
        ):
            st.text(text)
    st.download_button(
        "Скачать отчёт JSON",
        data=report.model_dump_json(indent=2),
        file_name=f"wb-{report.summary.period.start}-v{report.revision}.json",
        mime="application/json",
        on_click="ignore",
    )


def render_wb_reports(owner_id: str) -> None:
    """Выбрать/собрать версию отчёта; rerun выполняет только чтение SQLite.

    Текущие WB_ACCOUNT_ID/WB_MODE ограничивают список. WB_ENABLED=false запрещает
    новый сбор, но позволяет открыть сохранённые версии того же режима и кабинета.
    Обновление использует неделю и YoY открытого снимка, а не значения формы.
    """
    settings = WBSettings()
    store = WBReportStore(
        settings.database_path, owner_id, settings.account_id, settings.mode
    )
    service = WBReportService(
        WBWeeklySummaryService(WBService(settings, owner_id)), store
    )
    st.title("Отчёты Wildberries")
    st.caption(
        "Открытие готовой версии не вызывает модель и WB. Обновление создаёт новую версию."
    )
    today = datetime.now(MOSCOW).date()
    last_monday = today - timedelta(days=today.weekday() + 7)
    with st.form("wb_report_form"):
        week = st.date_input(
            "Начало недели (понедельник)", value=last_monday, key="wb_report_week"
        )
        include_yoy = st.checkbox(
            "Сравнить с той же ISO-неделей прошлого года", key="wb_report_yoy"
        )
        create = st.form_submit_button(
            "Сформировать отчёт", disabled=not settings.enabled
        )
    if not settings.enabled:
        st.info(
            "Сбор отключён: для него задайте WB_ENABLED=true. Сохранённые отчёты доступны."
        )
    if create:
        try:
            with st.spinner("Собираю WB-отчёт…"):
                result = asyncio.run(service.create(week, include_yoy=include_yoy))
            st.session_state.wb_open_report = result.report_id
        except ValueError as error:
            st.error(str(error))
        except Exception:
            st.error(
                "Не удалось сформировать отчёт. Проверьте источник и локальное хранилище; готовые версии сохранены."
            )
    rows = asyncio.run(store.recent())
    if not rows:
        st.info("Сохранённых отчётов пока нет.")
        return
    status_labels = {
        "ready": "готов",
        "running": "сбор не завершён",
        "failed": "ошибка сбора",
    }
    labels = {
        row[
            "id"
        ]: f"{row['week_start']} · версия {row['revision']} · {status_labels[row['status']]}"
        for row in rows
    }
    selected = st.selectbox(
        "Сохранённые запуски",
        options=list(labels),
        format_func=labels.get,
        key="wb_report_selection",
    )
    if st.button("Открыть отчёт", key="wb_report_open"):
        st.session_state.wb_open_report = selected
    report_id = st.session_state.get("wb_open_report")
    if not report_id:
        return
    report = asyncio.run(store.get(report_id))
    if report is None:
        st.warning(
            "Готовый снимок недоступен. Сбор ещё не завершён, был прерван или закончился ошибкой. При необходимости сформируйте новую версию."
        )
        return
    if st.button(
        "Обновить открытый отчёт",
        key="wb_report_refresh",
        disabled=not settings.enabled,
    ):
        try:
            with st.spinner("Создаю новую версию…"):
                result = asyncio.run(
                    service.create(
                        report.summary.period.start,
                        include_yoy=report.include_yoy,
                        parent_id=report.report_id,
                    )
                )
            st.session_state.wb_open_report = result.report_id
            st.rerun()
        except Exception:
            st.error("Не удалось обновить отчёт. Предыдущая версия сохранена.")
    render_report(report)
