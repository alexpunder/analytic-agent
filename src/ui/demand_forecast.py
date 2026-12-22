"""Показать факт и прогноз из готового локального снимка."""

import asyncio
import sqlite3
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import plotly.graph_objects as go
import streamlit as st
from pydantic import ValidationError

from src.analytics.demand_forecast import DemandBacktest
from src.analytics.demand_history import DemandHistoryInput, build_demand_history
from src.core.config import AppSettings
from src.integrations.onec.odata import ODataIssue, ODataSettings
from src.integrations.onec.odata_planning import PlanningProfile
from src.reports.demand_forecast import (
    AVAILABILITY_LABELS,
    LIMITATION_LABELS,
    METHOD_LABELS,
    Snapshot,
    read_forecast_snapshot,
)
from src.reports.owners.presentation import REPORT_QUERY_KEY
from src.reports.report_forecast import QUERY_KEY, report_forecasts
from src.ui.charts import exact_label

PAGE = "Прогноз спроса"


def _show(value: Decimal | None) -> str:
    return exact_label(value) if value is not None else "—"


def _coordinate(value: Decimal | None) -> float | None:
    if value is None or not value.is_finite() or abs(value) > 2**53 - 1:
        return None
    return float(value)


def open_report_forecast(report_id: str) -> None:
    st.query_params[QUERY_KEY] = report_id
    st.session_state["requested_section"] = PAGE


def _back_to_report(report_id: str) -> None:
    st.query_params[REPORT_QUERY_KEY] = report_id
    st.session_state["requested_section"] = "Отчёты руководителя"


def _discuss_forecast(report_id: str, forecast_id: str) -> None:
    st.session_state["requested_section"] = "Чат"
    st.session_state["requested_report_discussion"] = report_id
    st.session_state["requested_forecast_discussion"] = forecast_id


def _linked_forecast(settings: AppSettings, report_id: str) -> None:
    archive = report_forecasts(settings)
    report = asyncio.run(archive.archive.get(report_id))
    if report is None:
        st.warning("Исходный недельный отчёт недоступен.")
        return
    cutoff = report.context.periods.current.end + timedelta(days=1)
    st.caption(
        f"Розничный прогноз по отчёту от {report.context.periods.current.start:%d.%m.%Y}. ID {report_id}"
    )
    st.button("К недельному отчёту", on_click=_back_to_report, args=(report_id,))
    versions = asyncio.run(archive.versions(report_id))
    if settings.production_profile_path is not None:
        with st.form("linked_demand_forecast"):
            history = st.number_input("Глубина истории, недель", 4, 104, 16)
            horizon = st.number_input("Горизонт, недель", 1, 26, 4)
            target = st.date_input("Начало прогноза", cutoff, min_value=cutoff)
            generate = st.form_submit_button("Рассчитать и сохранить прогноз")
        if generate:
            try:
                profile = PlanningProfile.model_validate_json(
                    settings.resolve_path(settings.production_profile_path).read_bytes()
                )
                with st.spinner("Читаем закрытые продажи 1С и рассчитываем прогноз…"):
                    asyncio.run(
                        archive.create(
                            report_id,
                            ODataSettings(),
                            profile,
                            history_weeks=int(history),
                            horizon_weeks=int(horizon),
                            target_start=target,
                        )
                    )
            except ODataIssue as exc:
                st.warning(
                    f"История 1С недоступна для выбранного расчёта. Код {exc.code}."
                )
            except TimeoutError:
                st.warning("Истекло время чтения истории. Попробуйте меньшую глубину.")
            except (OSError, sqlite3.Error):
                st.warning("Не удалось прочитать профиль товаров или сохранить расчёт.")
            except ValidationError:
                st.warning("Проверьте формат товарного профиля и снимка истории.")
            except ValueError as exc:
                st.warning(str(exc))
            else:
                st.session_state.pop(f"forecast-version-{report_id}", None)
                st.rerun()
    if not versions:
        st.info(
            "У отчёта пока нет сохранённого прогноза."
            if settings.production_profile_path
            else "Для расчёта настройте товарный профиль AGENT_PRODUCTION_PROFILE_PATH."
        )
        return
    version = st.selectbox(
        "Версия прогноза",
        versions,
        format_func=lambda value: (
            f"{value.captured_at:%d.%m.%Y %H:%M %Z} · {value.forecast_id[:12]}"
        ),
        key=f"forecast-version-{report_id}",
    )
    saved = asyncio.run(archive.get(report_id, version.forecast_id))
    if saved is not None:
        st.caption(
            f"Снимок прогноза {saved.forecast.forecast_id} · История {saved.forecast.training_history_id}"
        )
        st.button(
            "Задать вопрос о прогнозе",
            on_click=_discuss_forecast,
            args=(report_id, saved.forecast.forecast_id),
        )
        _render_snapshot(saved.forecast, history=saved.history)


def render_demand_forecast(
    path: Path | None, *, settings: AppSettings | None = None
) -> None:
    st.title(PAGE)
    if settings is not None and (report_id := st.query_params.get(QUERY_KEY)):
        _linked_forecast(settings, report_id)
        return
    if path is None:
        st.info("Укажите файл готового прогноза в AGENT_DEMAND_FORECAST_PATH.")
        return
    try:
        snapshot = read_forecast_snapshot(path)
    except ValueError as exc:
        st.warning(str(exc))
        return
    _render_snapshot(snapshot)


def _render_snapshot(
    snapshot: Snapshot, *, history: DemandHistoryInput | None = None
) -> None:
    if isinstance(snapshot, DemandBacktest):
        if not snapshot.runs:
            st.info("В снимке нет прогнозных окон.")
            return
        run = st.selectbox(
            "Контрольное окно",
            snapshot.runs,
            index=len(snapshot.runs) - 1,
            format_func=lambda value: value.target_start.strftime("%d.%m.%Y"),
        )
    else:
        run = snapshot
    st.caption(
        f"{AVAILABILITY_LABELS[run.cutoff.availability]}. "
        f"Дата отсечения {run.cutoff.decision_at:%d.%m.%Y}. Горизонт {run.horizon_weeks} нед."
    )
    if not run.series:
        st.info("В снимке нет рядов прогноза.")
        return
    labels = history.labels if history else {}
    sku = st.selectbox(
        "SKU",
        sorted({item.sku for item in run.series}),
        format_func=lambda value: (
            f"{labels[value]} · {value}" if labels and value in labels else value
        ),
    )
    options = tuple(item for item in run.series if item.sku == sku)
    series = st.selectbox(
        "Метод", options, format_func=lambda item: METHOD_LABELS[item.method]
    )
    if series.limitation:
        st.warning(LIMITATION_LABELS[series.limitation])
    if series.mae_units is not None:
        st.caption(
            f"Средняя абсолютная ошибка {series.mae_units:.2f} шт. "
            f"по {series.paired_weeks} нед."
        )
    if isinstance(snapshot, DemandBacktest):
        scores = [score for score in snapshot.scores if score.sku == sku]
        if scores:
            st.subheader("Сравнение на контрольных неделях")
            st.dataframe(
                [
                    {
                        "Метод": METHOD_LABELS[score.method],
                        "Сопоставленных недель": score.paired_weeks,
                        "Средняя ошибка, шт.": _show(score.mae_units),
                        "Смещение объёма, шт.": _show(score.volume_bias_units),
                    }
                    for score in scores
                ],
                hide_index=True,
            )
    figure = go.Figure()
    recent = (
        tuple(week for week in build_demand_history(history).weeks if week.sku == sku)[
            -8:
        ]
        if history
        else ()
    )
    dates = [point.week_start for point in series.points]
    for label, x, values in (
        (
            "Факт",
            [week.week_start for week in recent] + dates,
            [week.net_units for week in recent]
            + [point.actual_units for point in series.points],
        ),
        ("Прогноз", dates, [point.predicted_units for point in series.points]),
    ):
        figure.add_scatter(
            x=x,
            y=[_coordinate(value) for value in values],
            text=[_show(value) for value in values],
            mode="lines+markers",
            name=label,
            connectgaps=False,
            hovertemplate="%{x|%d.%m.%Y}: %{text} шт.<extra>%{fullData.name}</extra>",
        )
    figure.update_layout(yaxis_title="Продажи нетто, шт.")
    st.plotly_chart(figure)
    st.dataframe(
        [
            {
                "Неделя": item.week_start.isoformat(),
                "Факт, шт.": _show(item.actual_units),
                "Прогноз, шт.": _show(item.predicted_units),
            }
            for item in series.points
        ],
        hide_index=True,
    )
