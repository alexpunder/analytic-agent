"""Печатная версия отчёта руководителя из сохранённых показателей."""

import os
from collections.abc import Iterable
from decimal import Decimal
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.graphics.shapes import Circle, Drawing, Line, Polygon, Rect, String
from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    Flowable,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from src.reports.formatting import exact_label, unit_label
from src.reports.owners.calculations import rounded
from src.reports.owners.constants import ChannelId, SectionId
from src.reports.owners.html import period_label
from src.reports.owners.models import MetricSeries, MonthPeriod, OwnerReport
from src.reports.owners.presentation import (
    CHANNELS,
    DATA_STATES,
    limitation_label,
)

FONT, BOLD = "OwnerReport", "OwnerReport-Bold"
PAPER = colors.HexColor("#F8F7F1")
INK = colors.HexColor("#20262B")
MUTED = colors.HexColor("#575F62")
BLUE = colors.HexColor("#29536A")
PAST = colors.HexColor("#A8C4D3")
YEAR = colors.HexColor("#D0CCC0")
LINE = colors.HexColor("#D7D4CA")
CARD = colors.HexColor("#EEEBE1")
GAIN = colors.HexColor("#15613A")
LOSS = colors.HexColor("#A43724")
GAIN_BG = colors.HexColor("#E8F0E7")
LOSS_BG = colors.HexColor("#F5E9E1")
WIDTH = A4[0] - 76
PERIODS = (
    ("current", "Эта неделя"),
    ("previous", "Прошлая"),
    ("year_ago", "Прошлый год"),
)
SHORT_CHANNEL = {
    ChannelId.ONLINE: "ИМ",
    ChannelId.GOLDEN_APPLE: "ЗЯ",
    ChannelId.WB: "WB",
    ChannelId.YANDEX: "ЯМ",
}


@lru_cache(maxsize=1)
def _fonts() -> None:
    windows = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    candidates = (
        (windows, "arial.ttf", "arialbd.ttf"),
        (
            Path("/usr/share/fonts/truetype/dejavu"),
            "DejaVuSans.ttf",
            "DejaVuSans-Bold.ttf",
        ),
        (
            Path("/usr/share/fonts/truetype/liberation2"),
            "LiberationSans-Regular.ttf",
            "LiberationSans-Bold.ttf",
        ),
        (Path("/System/Library/Fonts/Supplemental"), "Arial.ttf", "Arial Bold.ttf"),
    )
    for path, normal, bold in candidates:
        if (path / normal).is_file() and (path / bold).is_file():
            pdfmetrics.registerFont(TTFont(FONT, str(path / normal)))
            pdfmetrics.registerFont(TTFont(BOLD, str(path / bold)))
            pdfmetrics.registerFontFamily(FONT, normal=FONT, bold=BOLD)
            return
    raise ValueError(
        "Для PDF требуется системный шрифт Arial, DejaVu Sans или Liberation Sans."
    )


def _paragraph(text, *, size=9, bold=False, color=INK, align=TA_LEFT):
    style = ParagraphStyle(
        "report",
        fontName=BOLD if bold else FONT,
        fontSize=size,
        leading=size * 1.24,
        textColor=color,
        alignment=align,
    )
    return _PrintText(str(text), style)


class _PrintText(Paragraph):
    def __init__(self, text, style):
        self.plain_text = text
        super().__init__(escape(text), style)


class _PrintTable(Table):
    def __init__(self, data, widths, *, group_starts=(), total=False, cards=()):
        self.print_data = data
        self.print_widths = widths
        self.group_starts = group_starts
        self.has_total = total
        self.cards = cards
        super().__init__(
            data, colWidths=widths, repeatRows=0 if cards else 1, hAlign="LEFT"
        )


class _RoundedBox(Flowable):
    def __init__(self, blocks, *, fill=CARD, border=LINE, padding=9, gap=3, minimum=0):
        super().__init__()
        self.blocks = blocks
        self.fill = fill
        self.border = border
        self.padding = padding
        self.gap = gap
        self.minimum = minimum

    def wrap(self, availWidth, availHeight):
        self.width = availWidth
        inner = availWidth - 2 * self.padding
        self.heights = [block.wrap(inner, availHeight)[1] for block in self.blocks]
        content = sum(self.heights) + self.gap * max(0, len(self.heights) - 1)
        self.height = max(self.minimum, content + 2 * self.padding)
        return self.width, self.height

    def draw(self):
        self.canv.setFillColor(self.fill)
        self.canv.setStrokeColor(self.border)
        self.canv.setLineWidth(0.55)
        self.canv.roundRect(0, 0, self.width, self.height, 9, fill=1, stroke=1)
        y = self.height - self.padding
        for block, height in zip(self.blocks, self.heights, strict=True):
            y -= height
            block.drawOn(self.canv, self.padding, y)
            y -= self.gap


def _callout(*lines, size=8.5):
    return _RoundedBox([_paragraph(line, size=size) for line in lines if line])


def _prior_amount(series):
    return (
        _cell((series,), series.current.definition_id, role="previous")
        if series
        else "—"
    )


def _card_grid(cards, previous_label, year_label, *, annual=False, cohort=""):
    gap = 8
    width = (WIDTH - gap * 3) / 4
    grid = []
    for offset in range(0, len(cards), 4):
        cells = []
        for column, (value, label, earlier, last_year) in enumerate(
            cards[offset : offset + 4]
        ):
            if column:
                cells.append("")
            dark = offset == 0 and column == 0
            tint = colors.HexColor("#DCE8ED") if dark else MUTED
            cells.append(
                _RoundedBox(
                    [
                        _paragraph(label, size=8, color=tint),
                        _paragraph(
                            _cell((value,), value.current.definition_id)
                            if value
                            else "—",
                            size=13,
                            bold=True,
                            color=colors.white if dark else BLUE,
                        ),
                        _paragraph(
                            f"{year_label} · {_prior_amount(earlier)}",
                            size=8,
                            color=tint,
                        )
                        if annual
                        else _trend(
                            earlier,
                            align=TA_LEFT,
                            prefix=f"К {previous_label}: ",
                            dark=dark,
                        ),
                        _trend(
                            last_year,
                            "year_ago",
                            align=TA_LEFT,
                            prefix=f"К {year_label}{cohort if dark else ''}: ",
                            dark=dark,
                        ),
                    ],
                    fill=BLUE if dark else CARD,
                    border=BLUE if dark else LINE,
                    minimum=77,
                )
            )
        grid.append(cells + [""] * (7 - len(cells)))
    table = _PrintTable(
        grid,
        (width, gap, width, gap, width, gap, width),
        cards=tuple(
            cell for row in grid for cell in row if isinstance(cell, _RoundedBox)
        ),
    )
    table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), gap),
            ]
        )
    )
    return table


def _table(headers, rows, weights, *, text_columns=(0,), group_starts=(), total=False):
    rows = list(rows)
    widths = [WIDTH * weight / sum(weights) for weight in weights]
    data = [
        [
            _paragraph(
                value,
                size=8,
                bold=True,
                color=MUTED,
                align=TA_LEFT if col in text_columns else TA_RIGHT,
            )
            for col, value in enumerate(headers)
        ]
    ]
    data.extend(
        [
            value
            if isinstance(value, Paragraph)
            else _paragraph(
                value,
                size=8.5,
                bold=total and index == len(rows) - 1,
                color=MUTED if value == "—" else INK,
                align=TA_LEFT if col in text_columns else TA_RIGHT,
            )
            for col, value in enumerate(row)
        ]
        for index, row in enumerate(rows)
    )
    table = _PrintTable(data, widths, group_starts=group_starts, total=total)
    style = [
        ("LINEBELOW", (0, 0), (-1, 0), 0.85, MUTED),
        ("LINEBELOW", (0, 1), (-1, -1), 0.35, LINE),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]
    style.extend(
        ("LINEABOVE", (0, row + 1), (-1, row + 1), 0.8, MUTED)
        for row in group_starts
        if row
    )
    if total:
        style.extend(
            (
                ("BACKGROUND", (0, -1), (-1, -1), CARD),
                ("LINEABOVE", (0, -1), (-1, -1), 0.8, MUTED),
            )
        )
    style.extend(
        (
            "BACKGROUND",
            (column, index + 1),
            (column, index + 1),
            GAIN_BG if value.style.textColor == GAIN else LOSS_BG,
        )
        for index, row in enumerate(rows)
        for column, value in enumerate(row)
        if isinstance(value, Paragraph) and value.style.textColor in (GAIN, LOSS)
    )
    table.setStyle(TableStyle(style))
    return table


def _find(series: Iterable[MetricSeries], *ids: str) -> MetricSeries | None:
    by_id = {item.current.definition_id: item for item in series}
    return next(
        (
            by_id[key]
            for key in ids
            if key in by_id and by_id[key].current.value is not None
        ),
        None,
    )


def _value(series, role="current"):
    point = getattr(series, role) if series else None
    if point is None or point.value is None:
        return "—"
    return f"{exact_label(rounded(Decimal(point.value)))} {unit_label(point.unit, point.currency)}".rstrip()


def _delta(series, role="previous"):
    change = getattr(series, f"{role}_change") if series else None
    if change is None or change.absolute is None:
        return "—"
    signed = Decimal(change.absolute)
    sign = "+" if signed > 0 else "−" if signed < 0 else ""
    point = series.current
    unit = unit_label(point.unit, point.currency)
    absolute = f"{sign}{exact_label(rounded(abs(signed)))} {unit}".rstrip()
    if change.percent is None:
        return absolute
    signed = change.percent
    sign = "+" if signed > 0 else "−" if signed < 0 else ""
    return f"{absolute} ({sign}{exact_label(rounded(abs(signed)))} %)"


def _period_sentence(label, series):
    if series is None:
        return None
    trend = _delta(series)
    suffix = f", изменение к предыдущему периоду {trend}" if trend != "—" else ""
    return f"{label} — {_value(series)}{suffix}".rstrip(".") + "."


def _cell(series, *definitions, role="current", places=None, suffix=""):
    """Компактные числа таблицы. Единицы количества вынесены в заголовок."""
    for key in definitions:
        point = next(
            (getattr(row, role) for row in series if row.current.definition_id == key),
            None,
        )
        if point is None or point.value is None:
            continue
        precision = places if places is not None else (0 if point.currency else 2)
        value = exact_label(rounded(Decimal(point.value), precision))
        unit = unit_label(point.unit, point.currency)
        if point.currency and "labor_per_item" not in key:
            unit = "₽"
        return f"{value} {unit}{suffix}" if unit in {"₽", "%"} else f"{value}{suffix}"
    return "—"


def _trend(series, role="previous", *, align=TA_RIGHT, prefix="", dark=False):
    colors_by_sign = (
        (
            colors.HexColor("#A9E9BA"),
            colors.HexColor("#FFC6B5"),
            colors.HexColor("#DCE8ED"),
        )
        if dark
        else (GAIN, LOSS, MUTED)
    )
    gain, loss, neutral = colors_by_sign
    change = getattr(series, f"{role}_change") if series else None
    if change is None or change.percent is None:
        return _paragraph(f"{prefix}—", size=8.5, color=neutral, align=align)
    percent = rounded(change.percent, 0 if abs(change.percent) >= 1 else 1)
    sign, tint = (
        ("+", gain) if percent > 0 else ("−", loss) if percent < 0 else ("", neutral)
    )
    return _paragraph(
        f"{prefix}{sign}{exact_label(abs(percent))}%",
        size=8.5,
        color=tint,
        bold=bool(sign),
        align=align,
    )


def _chart(rows):
    """Векторные полосы за три периода с общей шкалой для одного показателя."""
    series = [(name, item) for name, item in rows if item is not None]
    if not series:
        return Spacer(1, 1)
    roles = (
        ("current", "Текущий", BLUE),
        ("previous", "Предыдущий", PAST),
        ("year_ago", "Годом ранее", YEAR),
    )
    roles = tuple(
        (role, title, tint)
        for role, title, tint in roles
        if any(
            (p := getattr(item, role))
            and p.value is not None
            and not (
                role == "previous"
                and item.year_ago
                and item.year_ago.period == p.period
            )
            for _, item in series
        )
    )
    values = [
        float(p.value)
        for _, item in series
        for role, _, _ in roles
        if (p := getattr(item, role)) and p.value is not None
    ]
    low, high = min(0, *values), max(0, *values)
    scale = (WIDTH - 155) / (high - low or 1)
    zero = 149 - low * scale
    # При сравнении трёх периодов оставляем место для таблицы всех магазинов.
    pitch = 4 if len(series) >= 9 else 6
    spacing = (5 if len(series) >= 9 else 11) + pitch * len(roles)
    chart = Drawing(WIDTH, spacing * len(series) + 25)
    chart.add(Line(zero, 5, zero, chart.height - 18, strokeColor=LINE, strokeWidth=0.6))
    for i, (_, title, tint) in enumerate(roles):
        x = 149 + i * 104
        chart.add(Rect(x, chart.height - 11, 8, 6, fillColor=tint, strokeColor=None))
        chart.add(
            String(
                x + 12,
                chart.height - 11,
                title,
                fontName=FONT,
                fontSize=7.4,
                fillColor=MUTED,
            )
        )
    for i, (name, item) in enumerate(series):
        y = chart.height - 25 - i * spacing
        label = name
        while pdfmetrics.stringWidth(label, FONT, 8) > 140:
            label = label[:-2].rstrip() + "…"
        chart.add(
            String(
                143,
                y - 2,
                label,
                fontName=FONT,
                fontSize=8,
                textAnchor="end",
                fillColor=INK,
            )
        )
        for offset, (role, _, tint) in enumerate(roles):
            point = getattr(item, role)
            if point and point.value is not None:
                length = float(point.value) * scale
                chart.add(
                    Rect(
                        min(zero, zero + length),
                        y - pitch * offset - pitch / 2,
                        max(0.5, abs(length)),
                        pitch - 1,
                        fillColor=tint,
                        strokeColor=None,
                    )
                )
    return chart


def _panels(panels):
    """Небольшие столбчатые диаграммы с независимой шкалой для каждого показателя."""
    panels = [(title, bars) for title, bars in panels if bars]
    if not panels:
        return Spacer(1, 0)
    chart = Drawing(WIDTH, 134)
    width = WIDTH / len(panels)
    for i, (title, bars) in enumerate(panels):
        x0 = i * width + 6
        chart.add(
            String(
                x0 + (width - 12) / 2,
                122,
                title,
                fontName=BOLD,
                fontSize=8,
                fillColor=INK,
                textAnchor="middle",
            )
        )
        low = min(0, *(number for _, number, _ in bars))
        high = max(0, *(number for _, number, _ in bars))
        scale = 77 / (high - low or 1)
        base = 17 - low * scale
        chart.add(
            Line(x0, base, x0 + width - 12, base, strokeColor=LINE, strokeWidth=0.55)
        )
        gap = (width - 12) / len(bars)
        bar_width = min(44, gap * 0.57)
        for j, (label, number, tint) in enumerate(bars):
            x = x0 + gap * (j + 0.5)
            height = number * scale
            chart.add(
                Rect(
                    x - bar_width / 2,
                    min(base, base + height),
                    bar_width,
                    max(0.6, abs(height)),
                    fillColor=tint,
                    strokeColor=None,
                )
            )
            rounded_value = rounded(Decimal(str(number)), 1 if high < 20 else 0)
            chart.add(
                String(
                    x,
                    base + max(0, height) + 4,
                    exact_label(rounded_value),
                    fontName=FONT,
                    fontSize=7.1,
                    fillColor=INK,
                    textAnchor="middle",
                )
            )
            chart.add(
                String(
                    x,
                    6,
                    label,
                    fontName=FONT,
                    fontSize=6.9,
                    fillColor=MUTED,
                    textAnchor="middle",
                )
            )
    return chart


def _bars(series, periods):
    tints = {"current": BLUE, "previous": PAST, "year_ago": YEAR}
    return [
        (title, float(point.value), tints[role])
        for role, title in reversed(periods)
        if series and (point := getattr(series, role)) and point.value is not None
    ]


def _mix(rows):
    amounts = [
        (name, item.current.value)
        for name, item in rows
        if item and item.current.value > 0
    ]
    if not amounts:
        return Spacer(1, 0)
    palette = (
        BLUE,
        colors.HexColor("#4C7993"),
        colors.HexColor("#7DA4BB"),
        PAST,
        colors.HexColor("#B75C3E"),
        colors.HexColor("#E3B595"),
        YEAR,
    )
    total = sum(value for _, value in amounts)
    drawing, x = Drawing(WIDTH, 40), 0
    for i, (label, value) in enumerate(amounts):
        share = float(value / total)
        width = WIDTH * share
        drawing.add(
            Rect(x, 4, width, 34, fillColor=palette[i % len(palette)], strokeColor=None)
        )
        if width >= 35 and pdfmetrics.stringWidth(label, FONT, 7.5) <= width - 5:
            tint = colors.white if i in (0, 1, 4) else INK
            drawing.add(
                String(
                    x + width / 2,
                    23,
                    label,
                    fontName=FONT,
                    fontSize=7.5,
                    fillColor=tint,
                    textAnchor="middle",
                )
            )
            drawing.add(
                String(
                    x + width / 2,
                    12,
                    f"{share:.0%}",
                    fontName=BOLD,
                    fontSize=8,
                    fillColor=tint,
                    textAnchor="middle",
                )
            )
        x += width
    return drawing


def _amount(item, role="current"):
    point = getattr(item, role) if item else None
    return float(point.value) if point and point.value is not None else None


def _finance_chart(rows):
    data = []
    for row in rows:
        series = row.series
        revenue = _amount(_find(series, "revenue"))
        if revenue is None:
            continue
        margin = _amount(_find(series, "gross_margin", "rask_gross_margin"))
        tint = BLUE
        if margin is None:
            margin = _amount(_find(series, "gross_margin_covered_rows"))
            tint = PAST
        data.append(
            (
                _channel(row.channel),
                revenue,
                margin,
                _amount(_find(series, "rask_operating_profit", "operating_profit")),
                _margin_rate(series),
                tint,
            )
        )
    if not data:
        return Spacer(1, 0)
    chart = Drawing(WIDTH, 137)
    values = [value for row in data for value in row[1:4] if value is not None]
    low, high = min(0, *values), max(0, *values)
    scale = 90 / (high - low or 1)
    bottom, left = 20, 42
    zero = bottom - low * scale
    for step in (0, 1, 2, 3):
        number = low + (high - low) * step / 3
        y = bottom + step * 30
        chart.add(Line(left, y, WIDTH - 1, y, strokeColor=LINE, strokeWidth=0.45))
        label = f"{number / 1_000_000:.1f}".replace(".", ",") + " млн"
        chart.add(
            String(
                left - 4,
                y - 2,
                label,
                fontName=FONT,
                fontSize=7,
                fillColor=MUTED,
                textAnchor="end",
            )
        )
    legend = [("Выручка", YEAR), ("Валовая маржа", BLUE)]
    if any(margin is not None and tint == PAST for _, _, margin, _, _, tint in data):
        legend.append(("Маржа по оценённым строкам", PAST))
    legend.append(("Опер. прибыль МП", LOSS))
    x = left
    for label, tint in legend:
        chart.add(Rect(x, 125, 8, 6, fillColor=tint, strokeColor=None))
        chart.add(
            String(x + 12, 125, label, fontName=FONT, fontSize=7.6, fillColor=MUTED)
        )
        x += 24 + pdfmetrics.stringWidth(label, FONT, 7.6)
    spacing = (WIDTH - left) / len(data)
    bar = min(38, spacing * 0.61)
    for i, (name, revenue, margin, profit, rate, margin_tint) in enumerate(data):
        x = left + spacing * (i + 0.5)
        for value, tint in ((revenue, YEAR), (margin, margin_tint)):
            if value is not None:
                height = value * scale
                chart.add(
                    Rect(
                        x - bar / 2,
                        min(zero, zero + height),
                        bar,
                        max(0.6, abs(height)),
                        fillColor=tint,
                        strokeColor=None,
                    )
                )
        if _shown(rate) and revenue > 0:
            chart.add(
                String(
                    x,
                    zero + revenue * scale + 4,
                    rate,
                    fontName=BOLD,
                    fontSize=7.5,
                    fillColor=INK,
                    textAnchor="middle",
                )
            )
        if profit is not None:
            y = zero + profit * scale
            chart.add(
                Polygon(
                    [x, y + 3.5, x + 3.5, y, x, y - 3.5, x - 3.5, y],
                    fillColor=LOSS,
                    strokeColor=None,
                )
            )
        chart.add(
            String(
                x,
                6,
                name,
                fontName=FONT,
                fontSize=7.4,
                fillColor=INK,
                textAnchor="middle",
            )
        )
    return chart


def _retail_drivers(stores):
    rows = []
    for store in stores:
        checks = _find(store.series, "sale_checks")
        average = _find(store.series, "average_check")
        points = []
        for role, tint in (("previous", PAST), ("current", BLUE)):
            a, b = _amount(checks, role), _amount(average, role)
            if a is not None and b is not None:
                points.append((a, b, tint))
        rows.append(
            (
                _store_name(store.entity.label),
                points,
                _amount(_find(store.series, "items_per_check")),
            )
        )
    all_points = [point for _, points, _ in rows for point in points]
    items = sorted(((-value, name) for name, _, value in rows if value is not None))
    if not all_points and not items:
        return Spacer(1, 0)
    chart = Drawing(WIDTH, max(115, 27 + 10 * len(items)))
    half, plot_width = WIDTH / 2, WIDTH / 2 - 46
    chart.add(
        String(
            0,
            chart.height - 11,
            "Чеки × средний чек",
            fontName=BOLD,
            fontSize=8.5,
            fillColor=INK,
        )
    )
    chart.add(
        String(
            half + 10,
            chart.height - 11,
            "Товаров в чеке, шт",
            fontName=BOLD,
            fontSize=8.5,
            fillColor=INK,
        )
    )
    if all_points:
        left, bottom = 35, 18
        plot_height = chart.height - 40
        max_x = max(max(p[0] for p in all_points), 1)
        max_y = max(max(p[1] for p in all_points), 1)
        for step in (0, 1, 2):
            y = bottom + plot_height * step / 2
            chart.add(
                Line(left, y, left + plot_width, y, strokeColor=LINE, strokeWidth=0.5)
            )
            chart.add(
                String(
                    left - 4,
                    y - 2,
                    exact_label(rounded(Decimal(str(max_y * step / 2)), 0)),
                    fontName=FONT,
                    fontSize=7,
                    fillColor=MUTED,
                    textAnchor="end",
                )
            )
        for _, points, _ in rows:
            positions = [
                (left + a / max_x * plot_width, bottom + b / max_y * plot_height, tint)
                for a, b, tint in points
            ]
            if len(positions) == 2:
                chart.add(
                    Line(
                        *positions[0][:2],
                        *positions[1][:2],
                        strokeColor=PAST,
                        strokeWidth=0.65,
                    )
                )
            for x, y, tint in positions:
                chart.add(Circle(x, y, 2.4, fillColor=tint, strokeColor=None))
        for step in (0, 1, 2):
            x = left + plot_width * step / 2
            chart.add(
                String(
                    x,
                    7,
                    exact_label(rounded(Decimal(str(max_x * step / 2)), 0)),
                    fontName=FONT,
                    fontSize=7,
                    fillColor=MUTED,
                    textAnchor="middle",
                )
            )
    if items:
        maximum = max(-items[0][0], 1)
        for i, (neg, name) in enumerate(items):
            y = chart.height - 24 - 10 * i
            x = half + 122
            while pdfmetrics.stringWidth(name, FONT, 7.2) > 102:
                name = name[:-2].rstrip() + "…"
            chart.add(
                String(
                    x - 5,
                    y - 1,
                    name,
                    fontName=FONT,
                    fontSize=7.2,
                    fillColor=INK,
                    textAnchor="end",
                )
            )
            length = min(0.98, -neg / maximum) * (half - 152)
            chart.add(
                Rect(x, y - 3, max(0.5, length), 5, fillColor=BLUE, strokeColor=None)
            )
            chart.add(
                String(
                    x + length + 4,
                    y - 1,
                    exact_label(rounded(Decimal(str(-neg)), 2)),
                    fontName=FONT,
                    fontSize=7,
                    fillColor=INK,
                )
            )
    return chart


def _heading(text) -> list:
    return [Spacer(1, 11), _paragraph(text, size=10, bold=True), Spacer(1, 5)]


def _channel(channel: ChannelId) -> str:
    return SHORT_CHANNEL.get(channel, CHANNELS[channel])


def _store_name(label: str) -> str:
    prefix, _, name = label.partition(": ")
    return name if prefix in {"ТТ СПБ", "ТТ МСК"} and name else label


def _shown(value: str) -> bool:
    return value != "—"


def _margin_rate(series, role="current"):
    full = _cell(series, "margin_percent", "rask_margin_percent", role=role, places=1)
    if _shown(full):
        return full
    return _cell(series, "margin_percent_covered_rows", role=role, places=1, suffix="*")


def _economy_tables(
    rows,
    company,
    previous,
    old,
    prior_label,
    current_label,
    delta_header,
    *,
    annual=False,
):
    main, history = [], []
    for row in rows:
        series, channel = row.series, _channel(row.channel)
        revenue = _find(series, "revenue")
        cost = _cell(series, "cost", "rask_cost")
        margin = _cell(series, "gross_margin", "rask_gross_margin")
        current_rate = _margin_rate(series)
        prior_margin = _cell(
            series, "gross_margin", "rask_gross_margin", role="previous"
        )
        main.append(
            (
                channel,
                _cell(series, "revenue"),
                _prior_amount(revenue) if annual else _trend(revenue),
                _trend(revenue, "year_ago"),
                cost
                if _shown(cost)
                else _cell(series, "cost_covered_rows", suffix="*"),
                margin
                if _shown(margin)
                else _cell(series, "gross_margin_covered_rows", suffix="*"),
                current_rate,
                _cell(series, "rask_operating_profit", "operating_profit"),
            )
        )
        if revenue:
            history.append(
                (
                    channel,
                    _cell(series, "revenue", role="previous"),
                    prior_margin
                    if _shown(prior_margin)
                    else _cell(
                        series, "gross_margin_covered_rows", role="previous", suffix="*"
                    ),
                    _margin_rate(series, "previous"),
                    margin
                    if _shown(margin)
                    else _cell(series, "gross_margin_covered_rows", suffix="*"),
                    current_rate,
                )
            )
    main.append(
        (
            "Итого"
            if company and company.current.definition_id == "revenue"
            else "Итого по охвату",
            _cell((company,), company.current.definition_id) if company else "—",
            _prior_amount(previous) if annual else _trend(previous),
            _trend(old, "year_ago"),
            "—",
            "—",
            "—",
            "—",
        )
    )
    return (
        _table(
            (
                "Канал",
                "Выручка",
                delta_header,
                "Δ г/г",
                "Себестоимость",
                "Валовая маржа",
                "Маржа, %",
                "Опер. прибыль МП",
            ),
            main,
            (1.34, 1.14, 1.14 if annual else 0.71, 0.65, 1.3, 1.15, 0.70, 1.24),
            total=True,
        ),
        _table(
            (
                "Канал",
                f"Выручка {prior_label}",
                f"Маржа {prior_label}",
                "%",
                f"Маржа {current_label}",
                "%",
            ),
            history,
            (1.65, 1.2, 1.25, 0.6, 1.3, 0.6),
        ),
    )


def _retail_table(stores, prior_label, prior_year, delta_header, *, annual=False):
    rows = []
    for row in stores:
        s = row.series
        revenue = _find(s, "revenue")
        rows.append(
            (
                _store_name(row.entity.label),
                _cell(s, "revenue"),
                _prior_amount(revenue) if annual else _trend(revenue),
                _trend(revenue, "year_ago"),
                _cell(s, "sale_checks"),
                _cell(s, "sale_checks", role="previous"),
                _cell(s, "average_check"),
                _cell(
                    s, "items_per_check" if annual else "average_check", role="previous"
                ),
                _cell(s, "average_check", role="year_ago"),
                _cell(s, "items_per_check"),
            )
        )
    return _table(
        (
            "Магазин",
            "Выручка",
            delta_header,
            "Δ г/г",
            "Чеки",
            f"Чеки {prior_label}",
            "Ср. чек",
            f"Шт в чеке {prior_year}" if annual else f"Ср. чек {prior_label}",
            f"Ср. чек {prior_year}",
            "Шт в чеке",
        ),
        rows,
        (
            1.65,
            1.18,
            1.18 if annual else 0.63,
            0.63,
            0.55,
            0.88,
            0.92,
            0.95,
            0.95,
            0.75,
        ),
    )


def _market_table(rows, periods, period_header):
    values, starts = [], []
    keys = (
        "orders_units",
        "orders_value",
        "realized_units",
        "realization_to_orders",
        "average_price",
        "revenue",
    )
    for channel in rows:
        starts.append(len(values))
        for role, period in periods:
            cells = tuple(_cell(channel.series, key, role=role) for key in keys)
            if role == "current" or any(map(_shown, cells)):
                values.append(
                    (
                        _channel(channel.channel) if len(values) == starts[-1] else "",
                        period,
                        *cells,
                    )
                )
    return _table(
        (
            "Площадка",
            period_header,
            "Заказы, шт",
            "Заказы, ₽",
            "Реализация, шт",
            "Реализ. к заказам",
            "Ср. цена",
            "Выручка",
        ),
        values,
        (0.9, 1.04, 0.85, 1.1, 1.05, 1.1, 0.9, 1.16),
        text_columns=(0, 1),
        group_starts=starts,
    )


COMMERCIAL_DRIVERS = {
    ChannelId.ONLINE: ("заказы", "shipment_documents", "average_shipment"),
    ChannelId.WHOLESALE: ("клиенты", "clients", "revenue_per_client"),
    ChannelId.GOLDEN_APPLE: ("отгрузки", "shipment_documents", "average_shipment"),
}


def _commercial_table(rows, periods):
    values, starts = [], []
    for channel in rows:
        meaning, quantity, average = COMMERCIAL_DRIVERS[channel.channel]
        starts.append(len(values))
        for role, period in periods:
            cells = tuple(
                _cell(channel.series, key, role=role)
                for key in (quantity, average, "revenue")
            )
            if role == "current" or any(map(_shown, cells)):
                values.append(
                    (
                        _channel(channel.channel) if len(values) == starts[-1] else "",
                        period,
                        meaning,
                        *cells,
                    )
                )
    return _table(
        ("Канал", "Период", "Что считаем", "Количество", "Средний", "Выручка"),
        values,
        (0.82, 1.15, 1.25, 1, 1.25, 1.3),
        text_columns=(0, 1, 2),
        group_starts=starts,
    )


def _production_table(areas, prior_label):
    def value(series, metric, role="current", *, places=None):
        full = _cell(series, metric, role=role, places=places)
        return (
            full
            if _shown(full)
            else _cell(
                series, f"recorded_{metric}", role=role, places=places, suffix="*"
            )
        )

    rows = []
    for name, s in areas:
        rows.append(
            (
                name,
                value(s, "output_units"),
                value(s, "output_units", "previous"),
                _trend(_find(s, "output_units")),
                value(s, "hours"),
                value(s, "hours", "previous"),
                value(s, "productivity", places=1),
                value(s, "productivity", "previous", places=1),
                value(s, "labor_per_item", places=1),
                value(s, "labor_per_item", "previous", places=1),
            )
        )
    return _table(
        (
            "Цех",
            "Выпуск, шт",
            prior_label.capitalize(),
            "Изм.",
            "Часы",
            f"Часы {prior_label}",
            "Шт/час",
            f"Шт/час {prior_label}",
            "₽/шт",
            f"₽/шт {prior_label}",
        ),
        rows,
        (1.35, 1, 0.8, 0.63, 0.55, 0.92, 0.7, 0.97, 0.6, 0.9),
    )


def _product_table(products, prior_label):
    return _table(
        (
            "#",
            "Товар",
            "Выручка",
            "Шт",
            prior_label.capitalize(),
            f"Шт {prior_label}",
            "Изм.",
        ),
        (
            (
                i,
                name,
                _cell(s, "revenue"),
                _cell(s, "units"),
                _cell(s, "revenue", role="previous"),
                _cell(s, "units", role="previous"),
                _trend(_find(s, "revenue")),
            )
            for i, (name, s) in enumerate(products, 1)
        ),
        (0.3, 2.95, 1.1, 0.58, 1.08, 0.78, 0.65),
        text_columns=(0, 1),
    )


def report_pdf_filename(report: OwnerReport) -> str:
    period = report.context.periods.current
    return f"owner-report-{period.start}-{period.end}-v{report.revision}.pdf"


def render_report_pdf(report: OwnerReport) -> bytes:
    """А4 с таблицами, графиками и источниками. Значения берутся из архива."""
    output = BytesIO()
    current = report.context.periods.current
    report_title = _report_title(report)
    period = period_label(current)
    doc = SimpleDocTemplate(
        output,
        pagesize=A4,
        leftMargin=32,
        rightMargin=32,
        topMargin=46,
        bottomMargin=36,
        title=report_title,
        subject=period,
    )

    def frame(canvas, doc):
        canvas.saveState()
        canvas.setFillColor(PAPER)
        canvas.rect(0, 0, *A4, stroke=0, fill=1)
        canvas.setFillColor(MUTED)
        canvas.setFont(FONT, 8)
        canvas.drawString(38, A4[1] - 29, f"УПРАВЛЕНЧЕСКИЙ ОТЧЁТ  /  {period}")
        canvas.drawString(38, 21, f"Снимок {report.id} · версия {report.revision}")
        canvas.drawRightString(A4[0] - 38, 21, str(doc.page))
        canvas.restoreState()

    doc.build(_report_story(report), onFirstPage=frame, onLaterPages=frame)
    return output.getvalue()


def _report_title(report: OwnerReport) -> str:
    if isinstance(report.context.periods.current, MonthPeriod):
        return "Отчёт руководителя за " + report.context.periods.current.title.lower()
    return "Еженедельный отчёт для ЛПР"


def _report_story(report: OwnerReport) -> list[Flowable]:
    """Один набор печатных блоков для обоих форматов PDF."""
    _fonts()
    current = report.context.periods.current
    is_month = isinstance(current, MonthPeriod)
    annual = (
        is_month
        and current.kind == "year"
        and report.context.periods.year_ago == report.context.periods.previous
    )
    short = (
        {"month": "мес.", "half_year": "полуг.", "year": "год"}[current.kind]
        if is_month
        else ""
    )
    sections = {section.id: section for section in report.sections}
    summary = sections[SectionId.SUMMARY].payload
    economy = sections[SectionId.CHANNEL_ECONOMICS].payload
    retail = sections[SectionId.RETAIL].payload
    stores = sorted(
        retail.stores, key=lambda row: -(_amount(_find(row.series, "revenue")) or 0)
    )
    markets = sections[SectionId.MARKETPLACES].payload
    commercial = sections[SectionId.COMMERCIAL_CHANNELS].payload
    production = sections[SectionId.PRODUCTION_PRODUCTS].payload
    methodology = sections[SectionId.METHODOLOGY].payload
    company = _find(summary.series, "revenue", "covered_revenue")
    groups = [(CHANNELS[row.channel], row.series) for row in economy.rows]
    story = []

    def chapter(title):
        if story:
            story.append(PageBreak())
        story.extend((_paragraph(title, size=21, bold=True), Spacer(1, 8)))

    chapter(_report_title(report))
    comparison = " · ".join(
        f"{label} {period_label(span)}"
        for label, span in (
            ("Предыдущий период", report.context.periods.previous),
            ("Годом ранее", report.context.periods.year_ago),
        )
        if span is not None and not (annual and label == "Предыдущий период")
    )
    story.extend((_paragraph(comparison, color=MUTED), Spacer(1, 9)))
    previous = summary.comparable_previous[0] if summary.comparable_previous else None
    old = summary.comparable_year_ago[0] if summary.comparable_year_ago else None
    cards = [(company, "Компания · выручка", previous, old)]
    for name, series in groups:
        revenue = _find(series, "revenue")
        if revenue:
            cards.append((revenue, name, revenue, revenue))
    prior = report.context.periods.previous
    card_previous = (
        f"нед. {prior.start.isocalendar().week}"
        if prior and not is_month
        else "пред. периоду"
    )
    year_span = report.context.periods.year_ago
    cohort = (
        f" ({len(summary.year_ago_channels)} из {len(summary.total_channels)})"
        if old and set(summary.year_ago_channels) != set(summary.total_channels)
        else ""
    )
    story.append(
        _card_grid(
            cards,
            card_previous,
            year_span.start.year if year_span else current.start.year - 1,
            annual=annual,
            cohort=cohort,
        )
    )
    highlights = []
    for label, metric, channels, role in (
        ("К предыдущему периоду", previous, summary.previous_channels, "previous"),
        ("К прошлому году", old, summary.year_ago_channels, "year_ago"),
    ):
        if metric and not (annual and role == "previous"):
            highlights.append(
                f"{label}: {_delta(metric, role)}. Сопоставимые каналы — {', '.join(CHANNELS[c] for c in channels)}."
            )
    changes = [
        (name, value)
        for name, items in groups
        if (value := _find(items, "revenue")) is not None
        and value.previous_change
        and value.previous_change.absolute is not None
    ]
    for name, value in sorted(
        changes, key=lambda row: -abs(row[1].previous_change.absolute)
    )[:3]:
        highlights.append(
            f"{name} — выручка {_value(value)}, изменение к предыдущему периоду {_delta(value)}."
        )
    if summary.missing_revenue_channels:
        highlights.append(
            "Пропуски выручки: "
            + ", ".join(CHANNELS[c] for c in summary.missing_revenue_channels)
            + "."
        )
    stock = _find(summary.series, "physical_stock")
    if stock:
        highlights.append(
            f"Физический остаток выбранного ассортимента — {_value(stock)}".rstrip(".")
            + "."
        )
    if highlights:
        story.extend((_callout(*(f"• {line}" for line in highlights)), Spacer(1, 5)))
    story.extend(
        (
            *_heading("Выручка по каналам"),
            _chart((name, _find(series, "revenue")) for name, series in groups),
        )
    )

    previous_period = report.context.periods.previous
    prior_label = (
        f"прош. {short}"
        if is_month
        else f"нед. {previous_period.start.isocalendar().week}"
        if previous_period
        else "пред. нед."
    )
    current_label = (
        f"тек. {short}" if is_month else f"нед. {current.start.isocalendar().week}"
    )
    prior_year = (
        report.context.periods.year_ago.start.year
        if report.context.periods.year_ago
        else current.start.year - 1
    )
    periods = (
        (
            ("current", current.title),
            ("previous", "Прошлый"),
            ("year_ago", "Прошлый год"),
        )
        if is_month
        else PERIODS
    )
    graph_periods = (
        ("current", current_label.capitalize()),
        ("previous", prior_label.capitalize()),
        ("year_ago", str(prior_year)),
    )

    if annual:
        periods = tuple(p for p in periods if p[0] != "previous")
        graph_periods = tuple(p for p in graph_periods if p[0] != "previous")

    chapter("Каналы: выручка и маржа")
    by_channel = [
        (_channel(row.channel), _find(row.series, "revenue")) for row in economy.rows
    ]
    delta_header = (
        f"Выручка {prior_year}" if annual else f"Δ {short}" if is_month else "Δ нед."
    )
    current_table, prior_table = _economy_tables(
        economy.rows,
        company,
        previous,
        old,
        prior_label,
        current_label,
        delta_header,
        annual=annual,
    )
    story.extend(
        (
            *_heading("Структура выручки"),
            _mix(by_channel),
            *_heading("Выручка, валовая маржа и операционная прибыль МП"),
            _finance_chart(economy.rows),
            Spacer(1, 7),
            current_table,
        )
    )
    coverages = [
        f"{_channel(row.channel)} {_cell(row.series, 'cost_revenue_coverage')}"
        for row in economy.rows
        if _find(row.series, "cost_revenue_coverage")
    ]
    cost_notes = [
        "Себестоимость площадок и их операционная прибыль — по данным Раска. Маржа компании требует полного покрытия каналов 1С."
    ]
    cost_notes.extend(
        note
        for note in sections[SectionId.CHANNEL_ECONOMICS].limitations
        if note.startswith("Пилотная оценка")
    )
    if cohort:
        cost_notes.append(
            f"Итог Δ г/г рассчитан по сопоставимым каналам{cohort}. "
            f"Сейчас {_cell((old,), 'revenue')}, год назад {_cell((old,), 'revenue', role='year_ago')}. "
            "Полная выручка текущего периода показана отдельно."
        )
    if coverages:
        cost_notes.insert(
            0,
            "* Себестоимость, маржа и процент маржи относятся к оценённым строкам. Покрытие выручки — "
            + ", ".join(coverages)
            + ".",
        )
    story.extend(
        (
            Spacer(1, 6),
            _callout(*cost_notes, size=8),
            *_heading(
                "Маржа неделей раньше" if not is_month else "Маржа за прошлый период"
            ),
            prior_table,
        )
    )

    chapter("Розница по магазинам")
    retail_revenue = _find(retail.series, "revenue")
    if retail_revenue:
        common = _find(retail.comparable_year_ago, "revenue")
        annual_note = None
        if retail_revenue.year_ago_change:
            annual_note = (
                f"К прошлому году по всем точкам {_delta(retail_revenue, 'year_ago')}."
            )
            if common:
                annual_note += f" По общим магазинам ({len(retail.comparable_store_ids)}) {_delta(common, 'year_ago')}."
        story.append(
            _callout(
                _period_sentence("Выручка розницы", retail_revenue),
                annual_note,
                _period_sentence("Чеки", _find(retail.series, "sale_checks")),
                _period_sentence("Средний чек", _find(retail.series, "average_check")),
            )
        )
    story.extend(
        (
            *_heading("Выручка магазинов"),
            _chart(
                (_store_name(row.entity.label), _find(row.series, "revenue"))
                for row in stores
            ),
            Spacer(1, 5),
            _retail_drivers(stores),
            Spacer(1, 7),
            _retail_table(stores, prior_label, prior_year, delta_header, annual=annual),
        )
    )

    chapter("Маркетплейсы")
    missing_order_amount = any(
        _shown(_cell(row.series, "revenue", role=role))
        and not _shown(_cell(row.series, "orders_value", role=role))
        for row in markets.rows
        for role, _ in periods
    )
    calendar_detail = any(
        src.methodology_version == "rask-calendar-v2"
        and any("ОПиУ, заказы" in line for line in src.limitations)
        for src in report.sources
    )
    wb = next((row.series for row in markets.rows if row.channel == ChannelId.WB), ())
    ozon = next(
        (row.series for row in markets.rows if row.channel == ChannelId.OZON), ()
    )
    market_notes = [
        line
        for line in (
            _period_sentence("Выручка WB", _find(wb, "revenue")),
            _period_sentence("Заказы Ozon", _find(ozon, "orders_units")),
        )
        if line
    ]
    if market_notes:
        story.append(_callout(*market_notes))
    story.extend(
        (
            *_heading("Wildberries: выручка, реализация и средняя цена"),
            _panels(
                [
                    (title, _bars(_find(wb, key), graph_periods))
                    for title, key in (
                        ("Выручка до СПП, ₽", "revenue"),
                        ("Реализация, шт", "realized_units"),
                        ("Ср. цена, ₽", "average_price"),
                    )
                ]
            ),
        )
    )
    story.extend(
        (
            *_heading("Заказы и реализация по площадкам, шт"),
            _panels(
                [
                    (
                        _channel(row.channel),
                        [
                            (f"{label} {kind}", float(point.value), color)
                            for role, label in (
                                ("previous", "Пред."),
                                ("current", "Тек."),
                            )
                            for key, kind, color in (
                                ("orders_units", "зак.", PAST),
                                ("realized_units", "реал.", BLUE),
                            )
                            if (item := _find(row.series, key))
                            and (point := getattr(item, role))
                            and point.value is not None
                        ],
                    )
                    for row in markets.rows
                ]
            ),
            Spacer(1, 7),
            _market_table(
                markets.rows, periods, current.title if is_month else "Неделя"
            ),
        )
    )
    story.extend(
        (
            Spacer(1, 5),
            _callout(
                "Выручка — реализация до СПП. Реализация к заказам показывает отношение показателей одного периода.",
                "Заказы в штуках и рублях и операционная прибыль взяты из детализации РАСК за те же даты. Данные могут отличаться от месячного ОПиУ."
                if calendar_detail
                else None,
                "Прочерк в сумме заказов означает, что нет детализации за все даты периода. Стоимость выкупов не заменяет сумму заказов."
                if missing_order_amount
                else None,
                size=8,
            ),
        )
    )
    chapter("Интернет-магазин, Опт и Золотое яблоко")
    commercial_notes = [
        line
        for row in commercial.rows
        if (
            line := _period_sentence(
                CHANNELS[row.channel], _find(row.series, "revenue")
            )
        )
    ]
    if commercial_notes:
        story.append(_callout(*commercial_notes))
    story.extend(
        (
            *_heading("Заказы ИМ, клиенты Опта и отгрузки ЗЯ"),
            _panels(
                [
                    (
                        f"{_channel(row.channel)} · {meaning}",
                        _bars(_find(row.series, quantity), graph_periods),
                    )
                    for row in commercial.rows
                    for meaning, quantity, _ in (COMMERCIAL_DRIVERS[row.channel],)
                ]
            ),
            Spacer(1, 7),
            _commercial_table(commercial.rows, periods),
        )
    )
    wholesale = next(
        (row.series for row in commercial.rows if row.channel == ChannelId.WHOLESALE),
        (),
    )
    concentration = _cell(wholesale, "top5_share")
    if _shown(concentration):
        story.extend(
            (
                *_heading("Концентрация выручки Опта"),
                _callout(
                    f"На пять крупнейших клиентов приходится {concentration} выручки Опта."
                ),
            )
        )

    chapter("Производство и товары")
    areas = [(row.entity.label, row.series) for row in production.areas]
    confirmed = _find(production.series, "output_units", "recorded_output_units")
    if confirmed:
        story.append(
            _callout(_period_sentence("Выпуск по подтверждённым строкам 1С", confirmed))
        )
    story.extend(
        (
            *_heading("Выпуск, шт"),
            _chart(
                (name, _find(s, "output_units", "recorded_output_units"))
                for name, s in areas
            ),
            Spacer(1, 7),
            _production_table(areas, prior_label),
        )
    )
    production_notes = []
    if any(
        point and point.value is not None
        for _, series in areas
        for metric in series
        if metric.current.definition_id.startswith("recorded_")
        for point in (metric.current, metric.previous)
    ):
        production_notes.append(
            "* Показатель рассчитан по учтённым строкам выпуска или часам табеля. "
            "Изменение выпуска показывается при полном покрытии обоих периодов."
        )
    for source in report.sources:
        if source.binding_key == "production-timesheet" and source.limitations:
            if source.limitations[0].startswith(("За ", "По регистру")):
                production_notes.append(source.limitations[0])
    if any(
        source.binding_key == "production-labor-rate" and source.snapshot_id
        for source in report.sources
    ):
        production_notes.append(
            "₽/шт — оценка прямой оплаты по ноябрьским ставкам участков из методики. "
            "Те же ставки используются для оценки декабря."
        )
    if production_notes:
        story.extend(
            (
                Spacer(1, 5),
                _callout(*production_notes, size=8),
            )
        )
    products = [(row.entity.label, row.series) for row in production.retail_online_top]
    story.extend(
        (
            *_heading("Топ-5 товаров Розницы и ИМ"),
            _chart((name, _find(s, "revenue")) for name, s in products),
            Spacer(1, 7),
            _product_table(products, prior_label),
        )
    )

    chapter("Источники и методика")
    notes = [DATA_STATES[report.data_status], *methodology.exclusions]
    notes.extend(note for section in report.sections for note in section.limitations)
    notes.extend(
        note
        for source in report.sources
        if source.binding_key == "onec-assemblies"
        for note in source.limitations
        if "частично" in note
    )
    if any(
        "Архив 1С за 2025" in text
        for source in report.sources
        for text in source.limitations
    ):
        notes.append(
            "Архив 1С за 2025 год · документы сняты с проведения и помечены на удаление. В рознице учтены пробитые чеки за вычетом возвратов."
        )
    for src in report.sources:
        if (
            src.period
            and year_span
            and src.period.start == year_span.start
            and (
                src.binding_key.startswith("rask-")
                or src.binding_key
                in {
                    "retail-odata",
                    "onec-online",
                    "onec-wholesale",
                    "onec-golden_apple",
                }
            )
            and src.data_status == "unavailable"
        ):
            notes.append(
                f"{_source_name(src.binding_key)} · нет годовой базы. {src.limitations[0] if src.limitations else ''}"
            )
    story.append(_callout(*dict.fromkeys(map(limitation_label, notes))))
    periods = (
        current,
        report.context.periods.previous,
        report.context.periods.year_ago,
    )
    sources = {}
    for source in report.sources:
        state = DATA_STATES[source.data_status]
        if source.binding_key == "onec-assemblies" and any(
            "учтён частично" in note for note in source.limitations
        ):
            state = DATA_STATES["partial"]
        source_period = source.period
        key = (source_period.start, source_period.end) if source_period else None
        sources.setdefault(source.binding_key, {})[key] = state
    story.extend(
        (
            *_heading("Покрытие источников по периодам"),
            _table(
                ("Источник", "Текущий", "Предыдущий", "Годом ранее"),
                (
                    (
                        _source_name(key),
                        *(
                            states.get(
                                (span.start, span.end),
                                states.get(None, "—") if span is current else "—",
                            )
                            if span
                            else "—"
                            for span in periods
                        ),
                    )
                    for key, states in sources.items()
                ),
                (1.65, 1, 1, 1),
            ),
        )
    )
    return story


def _source_name(key: str) -> str:
    if key.startswith("rask-"):
        return f"Раск · {CHANNELS.get(key.removeprefix('rask-'), key)}"
    return {
        "retail-odata": "1С · розница",
        "onec-product-lines": "1С · товарные строки",
        "onec-assemblies": "1С · выпуск продукции",
        "onec-online": "1С · интернет-магазин",
        "onec-wholesale": "1С · опт",
        "onec-golden_apple": "1С · Золотое яблоко",
        "onec-physical-stock": "1С · остатки",
        "owner-calculator": "Калькулятор себестоимости",
        "production-timesheet": "Производственный табель",
        "production-labor-rate": "Ставки производственного труда",
        "production-labor-reference": "Контрольные часы производства",
    }.get(key, key)
