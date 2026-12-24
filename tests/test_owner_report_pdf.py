"""Структура сводной таблицы и оформление недельной динамики."""

import sys

import pytest

from src.reports.owners.calculations import compare
from src.reports.owners.constants import ChannelId, Unit
from src.reports.owners.models import (
    ChannelRow,
    MetricSeries,
    ReportMetric,
    WeekPeriod,
)
from src.reports.owners.pdf import GAIN, LOSS, _economy_tables, _fonts, _margin_rate
from src.reports.owners.pdf_exports import (
    available_pdf_renderers,
    export_report_pdf,
    weasyprint_executable,
)
from src.reports.owners.weasy_pdf import render_print_html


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


def test_margin_rate_marks_covered_revenue_denominator():
    current = ReportMetric(
        id="partial-rate",
        definition_id="margin_percent_covered_rows",
        value="83.99",
        unit=Unit.PERCENT,
        channel=ChannelId.RETAIL,
        period=WeekPeriod(start="2026-12-14", end="2026-12-20"),
        methodology_version="fixture",
        source_refs=("fixture",),
        data_status="complete",
    )
    assert _margin_rate((MetricSeries(current=current),)) == "84\u00a0%*"


@pytest.mark.anyio
async def test_print_html_from_archived_report():
    from scripts.desktop_cases import synthetic
    from src.agent.runtime import create_runtime
    from src.chat.actions import archive
    from src.chat.summaries import run_card, summary_cards

    with synthetic():
        runtime = create_runtime()
        answer = await run_card(runtime, summary_cards()[0], [])
        report = await archive(runtime.settings).get(answer.owner_report_id)
    html = render_print_html(report)
    assert html.count('class="report-section"') == 7
    assert html.count('class="chart"') >= 1
    assert '<div class="cards">' in html and "300" in html
    assert "Маржа неделей раньше" in html and "Топ-5 товаров Розницы и ИМ" in html
    assert "Ламода" not in html
    assert export_report_pdf(report).startswith(b"%PDF-")


def test_installed_exports_use_only_bundled_weasyprint(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_WEASYPRINT_EXE", str(tmp_path / "external.exe"))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "Svodka-cli.exe"))
    assert available_pdf_renderers() == ("weasyprint",)
    assert weasyprint_executable() == tmp_path / "renderer" / "weasyprint.exe"
    with pytest.raises(ValueError, match="недоступен"):
        export_report_pdf(None, renderer="reportlab")
