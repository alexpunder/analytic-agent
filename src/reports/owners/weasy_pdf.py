"""Печатный HTML и локальный WeasyPrint для снимка отчёта."""

import base64
import os
import subprocess
from html import escape
from pathlib import Path
from string import Template

from reportlab.graphics.renderSVG import drawToString
from reportlab.graphics.shapes import Drawing
from reportlab.lib.enums import TA_RIGHT
from reportlab.platypus import PageBreak, Spacer

from src.reports.owners.html import period_label
from src.reports.owners.models import OwnerReport
from src.reports.owners.pdf import (
    BLUE,
    BOLD,
    FONT,
    GAIN,
    LOSS,
    _PrintTable,
    _PrintText,
    _report_story,
    _report_title,
    _RoundedBox,
)

ASSETS = Path(__file__).with_name("assets")


def _text(block: _PrintText, tag: str = "p") -> str:
    style = block.style
    colors = f"color:{style.textColor.hexval().replace('0x', '#')}"
    weight = 700 if style.fontName == BOLD else 400
    align = "right" if style.alignment == TA_RIGHT else "left"
    return (
        f'<{tag} style="font-size:{style.fontSize}pt;{colors};font-weight:{weight};'
        f'text-align:{align}">{escape(block.plain_text)}</{tag}>'
    )


def _box(block: _RoundedBox, *, card: bool = False) -> str:
    classes = "callout"
    if card:
        classes = "card company" if block.fill == BLUE else "card"
    parts = "".join(_text(part) for part in block.blocks)
    return f'<aside class="{classes}">{parts}</aside>'


def _table(block: _PrintTable) -> str:
    if block.cards:
        cards = "".join(_box(card, card=True) for card in block.cards)
        return f'<div class="cards">{cards}</div>'
    width = sum(block.print_widths)
    columns = "".join(
        f'<col style="width:{100 * column / width:.4f}%">'
        for column in block.print_widths
    )
    header, *rows = block.print_data
    heading = "".join(_text(cell, "th") for cell in header)
    body = []
    for index, row in enumerate(rows):
        kind = ""
        if block.has_total and index == len(rows) - 1:
            kind = "total"
        elif index in block.group_starts and index:
            kind = "group-start"
        cells = []
        for cell in row:
            color = cell.style.textColor
            trend = "gain" if color == GAIN else "loss" if color == LOSS else ""
            cells.append(f'<td class="{trend}">{_text(cell)}</td>')
        body.append(f'<tr class="{kind}">{"".join(cells)}</tr>')
    return (
        f"<table><colgroup>{columns}</colgroup><thead><tr>{heading}</tr></thead>"
        f"<tbody>{''.join(body)}</tbody></table>"
    )


def _chart(block: Drawing) -> str:
    svg = drawToString(block)
    # Убираем внешний DTD и даём каждому рисунку отдельную область идентификаторов.
    svg = svg[svg.index("<svg") :].replace(f"{BOLD};", "Arial; font-weight: bold;")
    svg = svg.replace(f"{FONT};", "Arial;")
    encoded = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return (
        '<img class="chart" alt="График показателей" '
        f'style="width:{block.width:.3f}pt" src="data:image/svg+xml;base64,{encoded}">'
    )


def render_print_html(report: OwnerReport) -> str:
    """Собрать семь разделов HTML из тех же блоков, что и у ReportLab."""
    parts = ['<section class="report-section">']
    for block in _report_story(report):
        if isinstance(block, PageBreak):
            parts.append('</section><section class="report-section">')
        elif isinstance(block, _PrintText):
            tag = (
                "h1"
                if block.style.fontSize == 21
                else "h2"
                if block.style.fontSize == 11
                else "p"
            )
            parts.append(_text(block, tag))
        elif isinstance(block, _PrintTable):
            parts.append(_table(block))
        elif isinstance(block, _RoundedBox):
            parts.append(_box(block))
        elif isinstance(block, Drawing):
            parts.append(_chart(block))
        elif isinstance(block, Spacer):
            parts.append(f'<div class="spacer" style="height:{block.height}pt"></div>')
        else:
            raise TypeError(
                f"Неизвестный блок печатного отчёта: {type(block).__name__}"
            )
    parts.append("</section>")
    template = Template((ASSETS / "owner_print.html").read_text(encoding="utf-8"))
    css = (ASSETS / "owner_print.css").read_text(encoding="utf-8")
    return template.substitute(
        title=escape(_report_title(report)),
        period=escape(period_label(report.context.periods.current)),
        snapshot=escape(f"Снимок {report.id} · версия {report.revision}"),
        css=css,
        content="".join(parts),
    )


def render_report_weasyprint(report: OwnerReport, executable: Path | None) -> bytes:
    """Отрисовать локальные HTML и SVG автономным конвертером."""
    return render_html_pdf(render_print_html(report), executable)


def render_html_pdf(html: str, executable: Path | None) -> bytes:
    if executable is None or not executable.is_file():
        raise ValueError("Исполняемый файл WeasyPrint не найден.")
    environment = os.environ.copy()
    environment.pop("WEASYPRINT_DLL_DIRECTORIES", None)
    try:
        process = subprocess.run(
            [str(executable), "--allowed-protocols", "data", "-", "-"],
            input=html.encode("utf-8"),
            capture_output=True,
            env=environment,
            timeout=90,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("Ошибка запуска WeasyPrint при подготовке PDF.") from exc
    if process.returncode or not process.stdout.startswith(b"%PDF-"):
        raise RuntimeError(
            f"WeasyPrint не создал PDF. Код выхода {process.returncode}."
        )
    return process.stdout
