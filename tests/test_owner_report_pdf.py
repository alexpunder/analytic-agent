"""Структура сводной таблицы и оформление недельной динамики."""

from src.reports.owners.calculations import compare
from src.reports.owners.constants import ChannelId, Unit
from src.reports.owners.models import ChannelRow, MetricSeries, ReportMetric, WeekPeriod
from src.reports.owners.pdf import GAIN, LOSS, _economy_tables, _fonts


def test_economics_table_groups_channels_and_highlights_signed_changes():
    _fonts()

    def row(channel, current_amount, previous_amount):
        metrics = {}
        for role, period, amount in (
            (
                "current",
                WeekPeriod(start="2026-12-14", end="2026-12-20"),
                current_amount,
            ),
            (
                "previous",
                WeekPeriod(start="2026-12-07", end="2026-12-13"),
                previous_amount,
            ),
        ):
            metrics[role] = ReportMetric(
                id=f"{channel}-{role}",
                definition_id="revenue",
                value=amount,
                unit=Unit.MONEY,
                currency="RUB",
                channel=channel,
                methodology_version="fixture",
                period=period,
                source_refs=("fixture",),
                data_status="complete",
            )
        series = MetricSeries(
            **metrics, previous_change=compare(metrics["current"], metrics["previous"])
        )
        return ChannelRow(channel=channel, series=(series,))

    current, previous = _economy_tables(
        [row(ChannelId.ONLINE, 120, 100), row(ChannelId.WHOLESALE, 80, 100)],
        None,
        None,
        None,
        "нед. 50",
        "нед. 51",
        "Δ нед.",
    )
    assert [cell.getPlainText() for cell in current._cellvalues[0]][:4] == [
        "Канал",
        "Выручка",
        "Δ нед.",
        "Δ г/г",
    ]
    assert [cells[0].getPlainText() for cells in current._cellvalues[1:3]] == [
        "ИМ",
        "Опт",
    ]
    rising, falling = (cells[2] for cells in current._cellvalues[1:3])
    assert (rising.getPlainText(), rising.style.textColor) == ("+20%", GAIN)
    assert (falling.getPlainText(), falling.style.textColor) == ("−20%", LOSS)
    assert previous._cellvalues[0][1].getPlainText() == "Выручка нед. 50"
