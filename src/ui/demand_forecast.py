"""Показать факт и прогноз из готового локального снимка."""

from decimal import Decimal
from pathlib import Path

import plotly.graph_objects as go
import streamlit as st

from src.analytics.demand_forecast import DemandBacktest
from src.reports.demand_forecast import (
    AVAILABILITY_LABELS,
    LIMITATION_LABELS,
    METHOD_LABELS,
    read_forecast_snapshot,
)
from src.ui.charts import exact_label

PAGE = "Прогноз спроса"


def _show(value: Decimal | None) -> str:
    return exact_label(value) if value is not None else "—"


def _coordinate(value: Decimal | None) -> float | None:
    if value is None or not value.is_finite() or abs(value) > 2**53 - 1:
        return None
    return float(value)


def render_demand_forecast(path: Path | None) -> None:
    st.title(PAGE)
    if path is None:
        st.info("Укажите файл готового прогноза в AGENT_DEMAND_FORECAST_PATH.")
        return
    try:
        snapshot = read_forecast_snapshot(path)
    except ValueError as exc:
        st.warning(str(exc))
        return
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
    sku = st.selectbox("SKU", sorted({item.sku for item in run.series}))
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
    dates = [point.week_start for point in series.points]
    for label, values in (
        ("Факт", [point.actual_units for point in series.points]),
        ("Прогноз", [point.predicted_units for point in series.points]),
    ):
        figure.add_scatter(
            x=dates,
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
