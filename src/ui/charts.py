"""Единое представление готовых точек: Plotly, точные подписи и таблица."""

import math
import re
from collections import defaultdict
from decimal import Decimal
from html import escape

import plotly.graph_objects as go
import streamlit as st

from src.reports.formatting import exact_label as exact_label
from src.reports.formatting import unit_label as unit_label
from src.reports.wb import ReportChart

PALETTE = ("#2563EB", "#94A3B8", "#0D9488", "#8B5CF6")
PERIOD_COLORS = {
    "Текущая неделя": PALETTE[0],
    "Предыдущая неделя": PALETTE[1],
    "Прошлый год": PALETTE[2],
    "Та же ISO-неделя прошлого года": PALETTE[2],
}


def _places(chart):
    return (
        2
        if chart.unit in {"money", "money_per_item", "RUB", "RUB/check", "units/check"}
        or chart.currency in {"RUB/check", "units/check"}
        else 0
    )


def chart_rows(chart: ReportChart) -> list[dict]:
    """Вернуть точные текстовые точки, включая не представимые в браузере числа."""
    return [
        {
            "Категория": p.label,
            "Период": p.period,
            "Значение": exact_label(p.value, min_places=_places(chart)),
            "Единица": unit_label(chart.unit, chart.currency),
        }
        for p in chart.points
    ]


def plotly_figure(
    chart: ReportChart, *, horizontal: bool = False
) -> tuple[go.Figure, int]:
    """Создать только кодом заданный столбчатый график без аналитических расчётов.

    Args:
        chart: Готовые подтверждённые точки одной метрики/валюты из снимка.
        horizontal: True для сравнения товаров/магазинов; False для периодов.

    Returns:
        Figure и число пропущенных небезопасных координат. Decimal остаётся
        точным в снимке/таблице/подсказке; float используется только в геометрии.
        Ноль показывается, NaN/бесконечность/переполнение/исчезающе малая точка —
        пропускаются явно. Нет URL, кода или формул от модели, событий со сбором.
    """
    groups, skipped = defaultdict(list), 0
    labels = {p.label for p in chart.points}
    for point in chart.points:
        number = Decimal(point.value)
        if not number.is_finite() or abs(number) > 2**53 - 1:
            skipped += 1
            continue
        coordinate = float(number)
        if not math.isfinite(coordinate) or (coordinate == 0 and number != 0):
            skipped += 1
            continue
        groups[point.period].append((point, coordinate))
    figure = go.Figure()
    for index, (period, values) in enumerate(groups.items()):
        categories = [
            escape(p.period if len(labels) == 1 and not horizontal else p.label)
            for p, _ in values
        ]
        coordinates = [v for _, v in values]
        figure.add_trace(
            go.Bar(
                name=escape(period),
                orientation="h" if horizontal else "v",
                x=coordinates if horizontal else categories,
                y=categories if horizontal else coordinates,
                marker_color=PERIOD_COLORS.get(period, PALETTE[index % len(PALETTE)]),
                marker_line_width=0,
                customdata=[
                    [
                        escape(p.label),
                        escape(p.period),
                        escape(exact_label(p.value, min_places=_places(chart))),
                        escape(unit_label(chart.unit, chart.currency)),
                    ]
                    for p, _ in values
                ],
                hovertemplate="<b>%{customdata[0]}</b><br>%{customdata[1]}<br>%{customdata[2]} %{customdata[3]}<extra></extra>",
            )
        )
    figure.update_layout(
        template="plotly_white",
        barmode="group",
        bargap=0.28,
        height=max(300, min(600, len(labels) * 42 + 110)) if horizontal else 340,
        margin={"l": 10, "r": 20, "t": 20, "b": 20},
        font={"family": "Arial, sans-serif", "size": 13},
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        legend={"orientation": "h", "y": 1.14, "x": 0},
        showlegend=len(labels) > 1 and len(groups) > 1,
    )
    value_axis = {
        "title": escape(unit_label(chart.unit, chart.currency)),
        "rangemode": "tozero",
        "gridcolor": "#E2E8F0",
        "zerolinecolor": "#94A3B8",
    }
    category_axis = {
        "title": None,
        "showgrid": False,
        "type": "category",
        "categoryorder": "array",
        "categoryarray": [escape(p.label) for p in chart.points]
        if horizontal or len(labels) > 1
        else [escape(p.period) for p in chart.points],
    }
    if horizontal:
        figure.update_xaxes(**value_axis)
        figure.update_yaxes(**category_axis, autorange="reversed")
    else:
        figure.update_yaxes(**value_axis)
        figure.update_xaxes(**category_axis)
    return figure, skipped


def render_chart(chart: ReportChart, *, key: str, horizontal: bool = False) -> None:
    """Показать готовый график с точной таблицей; взаимодействия не вызывают rerun."""
    title = re.sub(r"([\\`*_{}\[\]()#+.!|<>])", r"\\\1", chart.title)
    st.markdown(f"**{title}**")
    figure, skipped = plotly_figure(chart, horizontal=horizontal)
    if skipped:
        st.warning(
            "Часть значений нельзя точно разместить на графике браузера. Все исходные значения доступны в таблице."
        )
    if figure.data:
        st.plotly_chart(
            figure,
            width="stretch",
            theme="streamlit",
            key=key,
            on_select="ignore",
            config={
                "displaylogo": False,
                "modeBarButtonsToRemove": ["toImage", "lasso2d", "select2d"],
                "scrollZoom": False,
            },
        )
    else:
        st.info("Подтверждённых точек для графика нет.")
    with st.expander("Значения графика", expanded=False):
        st.dataframe(chart_rows(chart), hide_index=True, width="stretch")


def render_metric(label: str, value, unit: str, percent=None) -> None:
    """Показать готовое значение/изменение; null и нулевая база не подменяются нулём."""
    delta = None
    if value is not None and percent is not None:
        delta = (
            ("+" if percent > 0 else "") + exact_label(percent) + "% к прошлой неделе"
        )
    st.metric(
        label,
        f"{exact_label(value, min_places=2 if '₽' in unit or '/' in unit else 0)} {unit}"
        if value is not None
        else "—",
        delta=delta,
        delta_color="off",
        help="Готовые показатели сохранённого расчёта. Прочерк означает недоступное значение.",
    )


def render_timeline(series, *, key: str, unit: str, step: int = 1):
    """Показать датированные данные. Пропущенные дни или недели разрывают линию."""
    from datetime import timedelta

    figure = go.Figure()
    for label, values in series.items():
        if not values:
            continue
        days = sorted(values)
        if step:
            days = [
                days[0] + timedelta(days=i)
                for i in range(0, (days[-1] - days[0]).days + 1, step)
            ]
        figure.add_scatter(
            x=days,
            y=[float(values[d]) if d in values else None for d in days],
            text=[exact_label(values[d]) if d in values else "" for d in days],
            mode="lines+markers",
            name=label,
            connectgaps=False,
            line={"dash": "dash" if label == "Прогноз" else "solid"},
            hovertemplate="%{x|%d.%m.%Y} · %{text} "
            + unit
            + "<extra>%{fullData.name}</extra>",
        )
    figure.update_layout(yaxis_title=unit, legend={"orientation": "h", "y": -0.2})
    st.plotly_chart(figure, key=key, width="stretch", config={"displaylogo": False})
