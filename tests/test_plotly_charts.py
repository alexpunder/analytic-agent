"""Точная таблица/tooltip, отрицательные точки и безопасная браузерная граница."""

from decimal import Decimal

from src.reports.wb import ChartPoint, ReportChart
from src.ui.charts import chart_rows, plotly_figure, unit_label


def test_plotly_keeps_exact_money_and_signed_values():
    chart = ReportChart(
        title="Выручка",
        unit="money",
        currency="RUB",
        points=[
            ChartPoint(
                label="Магазин",
                period="Текущая неделя",
                value=Decimal("1000.10"),
                exact="1000.10",
            ),
            ChartPoint(
                label="Магазин",
                period="Предыдущая неделя",
                value=Decimal("-0.01"),
                exact="-0.01",
            ),
            ChartPoint(label="Другой", period="Текущая неделя", value=0, exact="0"),
        ],
    )
    original = chart.model_dump_json()
    figure, omitted = plotly_figure(chart, horizontal=True)
    assert omitted == 0 and figure.layout.xaxis.rangemode == "tozero"
    assert figure.data[0].customdata[0][2] == "1\u202f000,10"
    assert 0 in figure.data[0].x and figure.data[1].x == (-0.01,)
    assert chart.model_dump_json() == original
    assert chart_rows(chart)[0]["Единица"] == "₽"


def test_plotly_omits_large_and_underflow_without_losing_table():
    chart = ReportChart(
        title="Точки",
        unit="item",
        points=[
            ChartPoint(label=str(i), period="Неделя", value=v, exact=str(v))
            for i, v in enumerate((Decimal("1e50"), Decimal("1e-999"), Decimal("0.10")))
        ],
    )
    figure, omitted = plotly_figure(chart)
    assert omitted == 2 and len(figure.data[0].y) == 1
    assert len(chart_rows(chart)) == 3


def test_plotly_does_not_interpret_labels_as_html_or_code():
    chart = ReportChart(
        title="Тест",
        unit="units",
        points=[
            ChartPoint(label="<img src=x>", period="<script>", value=1, exact="wrong")
        ],
    )
    figure, _ = plotly_figure(chart)
    assert figure.data[0].name == "&lt;script&gt;"
    assert figure.data[0].customdata[0][0] == "&lt;img src=x&gt;"
    assert figure.data[0].customdata[0][2] == "1"
    assert "wrong" not in figure.to_json()


def test_units_do_not_turn_quantity_into_currency():
    assert unit_label("item", "RUB") == "шт."
    assert unit_label("money", "RUB") == "₽"
    assert unit_label("units", "units/check") == "шт./чек"
    assert unit_label("money_per_item", "RUB") == "₽/шт."
