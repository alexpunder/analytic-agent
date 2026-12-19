"""Единое представление готовых точек: Plotly, точные подписи и таблица."""

import math
import re
from collections import defaultdict
from decimal import Decimal
from html import escape

import plotly.graph_objects as go
import streamlit as st

from src.reports.wb import ReportChart

PALETTE = ("#2563EB", "#94A3B8", "#0D9488", "#8B5CF6")
PERIOD_COLORS = {
    "Текущая неделя": PALETTE[0],
    "Предыдущая неделя": PALETTE[1],
    "Прошлый год": PALETTE[2],
    "Та же ISO-неделя прошлого года": PALETTE[2],
}


def unit_label(unit: str, currency: str | None = None) -> str:
    """Понятная единица без догадки о валюте кабинета или конвертации."""
    labels = {
        "RUB": "₽",
        "RUB/check": "₽/чек",
        "checks": "чеки",
        "units": "шт.",
        "item": "шт.",
        "units/check": "шт./чек",
        "documents": "документы",
        "hours": "ч",
        "account_statistics_currency": "валюта кабинета",
        "percent": "%",
        "check": "чеки",
        "client": "клиенты",
        "document": "документы",
        "hour": "ч",
        "items_per_check": "шт./чек",
        "items_per_hour": "шт./ч",
        "ratio": "",
    }
    # В финансовой группе currency может быть задана и для количества в штуках.
    if currency in {"units/check", "RUB/check", "checks", "units"}:
        return labels[currency]
    if unit in {
        "item",
        "units",
        "checks",
        "percent",
        "hours",
        "documents",
        "units/check",
    }:
        return labels[unit]
    monetary_rates = {
        "money_per_item": "шт.",
        "money_per_check": "чек",
        "money_per_document": "док.",
        "money_per_client": "клиент",
        "money_per_hour": "ч",
    }
    if unit in monetary_rates:
        return labels.get(currency, currency or "ден. ед.") + "/" + monetary_rates[unit]
    return labels.get(currency or unit, currency or labels.get(unit, unit))


def exact_label(value: Decimal | int, *, min_places: int = 0) -> str:
    """Отформатировать точное число для текста без float и округления."""
    number = Decimal(value)
    if not number.is_finite():
        return "недоступно"
    if abs(number.adjusted()) > 100:
        return str(number)
    text = format(number, ",f").replace(",", "\u202f").replace(".", ",")
    whole, _, fraction = text.partition(",")
    fraction = fraction.rstrip("0").ljust(min_places, "0")
    return whole + ("," + fraction if fraction else "")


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
