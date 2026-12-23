"""Печатная версия отчёта руководителя из сохранённых показателей."""

import os
from collections.abc import Iterable
from decimal import Decimal
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.graphics.shapes import Drawing, Line, Rect, String
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from src.reports.formatting import exact_label, unit_label
from src.reports.owners.calculations import rounded
from src.reports.owners.constants import METRIC_SPECS, SectionId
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
WIDTH = A4[0] - 76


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


def _paragraph(text, *, size=9, bold=False, color=INK):
    style = ParagraphStyle(
        "report",
        fontName=BOLD if bold else FONT,
        fontSize=size,
        leading=size * 1.24,
        textColor=color,
    )
    return Paragraph(escape(str(text)), style)


def _table(headers, rows, weights):
    widths = [WIDTH * weight / sum(weights) for weight in weights]
    data = [
        [
            _paragraph(value, size=7.6, bold=True, color=colors.white)
            for value in headers
        ]
    ]
    data.extend([_paragraph(value, size=8) for value in row] for row in rows)
    table = Table(data, colWidths=widths, repeatRows=1, hAlign="LEFT")
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), BLUE),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, PAPER]),
                ("LINEBELOW", (0, 1), (-1, -1), 0.3, LINE),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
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
    absolute = exact_label(rounded(Decimal(change.absolute)))
    if change.percent is None:
        return absolute
    return f"{absolute} ({exact_label(rounded(change.percent))} %)"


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
        if any((p := getattr(item, role)) and p.value is not None for _, item in series)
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
    spacing = 11 + 6 * len(roles)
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
                        y - 6 * offset - 3,
                        max(0.5, abs(length)),
                        5,
                        fillColor=tint,
                        strokeColor=None,
                    )
                )
    return chart


def _heading(text) -> list:
    return [Spacer(1, 11), _paragraph(text, size=10, bold=True), Spacer(1, 5)]


def _period_rows(groups, ids, *, label=None):
    for name, series in groups:
        for key in ids:
            item = _find(series, key)
            if item is not None:
                yield (
                    name,
                    (label or {}).get(key, METRIC_SPECS[key][0]),
                    _value(item),
                    _value(item, "previous"),
                    _delta(item),
                    _value(item, "year_ago"),
                )


def _comparison_table(rows):
    rows = list(rows)
    if not rows:
        return _paragraph(
            "За выбранный период нет подтверждённых значений.", color=MUTED
        )
    return _table(
        ("Разрез", "Показатель", "Период", "Ранее", "Изменение", "Годом ранее"),
        rows,
        (1.25, 1.65, 1, 1, 1.12, 1),
    )


def report_pdf_filename(report: OwnerReport) -> str:
    period = report.context.periods.current
    return f"owner-report-{period.start}-{period.end}-v{report.revision}.pdf"


def render_report_pdf(report: OwnerReport) -> bytes:
    """А4 с таблицами, графиками и источниками. Значения берутся из архива."""
    _fonts()
    output = BytesIO()
    current = report.context.periods.current
    is_month = isinstance(current, MonthPeriod)
    report_title = (
        "Отчёт руководителя за месяц" if is_month else "Еженедельный отчёт для ЛПР"
    )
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

    sections = {section.id: section for section in report.sections}
    summary = sections[SectionId.SUMMARY].payload
    economy = sections[SectionId.CHANNEL_ECONOMICS].payload
    retail = sections[SectionId.RETAIL].payload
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

    chapter(report_title)
    comparison = " · ".join(
        f"{label} {period_label(span)}"
        for label, span in (
            ("Предыдущий период", report.context.periods.previous),
            ("Годом ранее", report.context.periods.year_ago),
        )
        if span is not None
    )
    story.extend((_paragraph(comparison, color=MUTED), Spacer(1, 9)))
    previous = summary.comparable_previous[0] if summary.comparable_previous else None
    old = summary.comparable_year_ago[0] if summary.comparable_year_ago else None
    cards = [(_value(company), "Компания · выручка", _delta(previous))]
    for name, series in groups:
        revenue = _find(series, "revenue")
        if revenue:
            cards.append((_value(revenue), name, _delta(revenue)))
    card_rows = [
        [
            [
                _paragraph(label, size=7.8, color=MUTED),
                _paragraph(value, size=12, bold=True, color=BLUE),
                _paragraph(detail, size=8),
            ]
            for value, label, detail in cards[i : i + 4]
        ]
        for i in range(0, len(cards), 4)
    ]
    tiles = Table(
        [row + [""] * (4 - len(row)) for row in card_rows], colWidths=[WIDTH / 4] * 4
    )
    tiles.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), CARD),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("BOX", (0, 0), (-1, -1), 0.5, LINE),
                ("INNERGRID", (0, 0), (-1, -1), 0.5, LINE),
            ]
        )
    )
    story.extend(
        (
            tiles,
            *_heading("Выручка по каналам"),
            _chart((name, _find(series, "revenue")) for name, series in groups),
        )
    )
    for label, metric, channels, role in (
        ("К предыдущему периоду", previous, summary.previous_channels, "previous"),
        ("К прошлому году", old, summary.year_ago_channels, "year_ago"),
    ):
        if metric:
            story.extend(
                (
                    _paragraph(
                        f"{label}: {_delta(metric, role)}. Сопоставимые каналы — {', '.join(CHANNELS[c] for c in channels)}."
                    ),
                    Spacer(1, 4),
                )
            )
    changes = [
        (name, value)
        for name, items in groups
        if (value := _find(items, "revenue")) is not None
        and value.previous_change
        and value.previous_change.absolute is not None
    ]
    if changes:
        story.extend(_heading("Главные изменения выручки к предыдущему периоду"))
        for name, value in sorted(
            changes, key=lambda row: -abs(row[1].previous_change.absolute)
        )[:3]:
            story.extend(
                (
                    _paragraph(f"{name} — {_value(value)}, изменение {_delta(value)}."),
                    Spacer(1, 3),
                )
            )
    if summary.missing_revenue_channels:
        story.append(
            _paragraph(
                "Пропуски выручки: "
                + ", ".join(CHANNELS[c] for c in summary.missing_revenue_channels),
                color=MUTED,
            )
        )
    stock = _find(summary.series, "physical_stock")
    if stock:
        story.extend(
            (
                *_heading("Оперативные показатели"),
                _paragraph(
                    f"Физический остаток выбранного ассортимента — {_value(stock)}."
                ),
            )
        )

    chapter("Каналы: выручка и маржа")
    audits = {a.channel: a for a in economy.cost_audit}
    finance_rows = []
    for row in economy.rows:
        revenue = _find(row.series, "revenue")
        if revenue is None:
            continue
        cost = _find(row.series, "cost", "rask_cost")
        partial = _find(row.series, "cost_covered_rows")
        coverage = _find(row.series, "cost_revenue_coverage")
        cost_text = _value(cost) if cost else _value(partial)
        if not cost and partial:
            cost_text += f" · покрытие {_value(coverage)}"
        margin = _find(row.series, "gross_margin", "rask_gross_margin")
        partial_margin = _find(row.series, "gross_margin_covered_rows")
        rate = _find(row.series, "margin_percent", "rask_margin_percent")
        net = _find(
            row.series, "rask_operating_profit", "operating_profit", "rask_ebitda"
        )
        source = (
            "Калькулятор"
            if row.channel in audits
            else "Раск"
            if _find(row.series, "rask_cost")
            else "—"
        )
        finance_rows.append(
            (
                CHANNELS[row.channel],
                _value(revenue),
                _delta(revenue),
                cost_text,
                f"{_value(margin)} ({_value(rate)})"
                if margin
                else f"{_value(partial_margin)} · по учтённым"
                if partial_margin
                else "—",
                _value(net),
                source,
            )
        )
    story.append(
        _table(
            (
                "Канал",
                "Выручка",
                "Изменение",
                "Себестоимость",
                "Валовая маржа",
                "Опер. итог МП",
                "База",
            ),
            finance_rows,
            (1.12, 0.95, 1, 1.2, 1.12, 0.92, 0.85),
        )
    )
    story.extend(
        (
            *_heading("Себестоимость и маржа за два периода"),
            _comparison_table(
                _period_rows(
                    groups,
                    (
                        "cost",
                        "cost_covered_rows",
                        "gross_margin_covered_rows",
                        "rask_cost",
                        "margin_percent",
                        "rask_margin_percent",
                    ),
                )
            ),
        )
    )
    for item in economy.cost_audit:
        if item.uncovered_count:
            names = ", ".join(gap.label for gap in item.gaps[:3])
            story.append(
                _paragraph(
                    f"{CHANNELS[item.channel]} · без оценки {item.uncovered_count} SKU. Примеры: {names}.",
                    size=8,
                    color=MUTED,
                )
            )

    chapter("Розница по магазинам")
    story.extend(
        (
            *_heading("Выручка торговых точек"),
            _chart(
                (row.entity.label, _find(row.series, "revenue"))
                for row in retail.stores
            ),
        )
    )
    store_rows = [
        (
            row.entity.label,
            _value(revenue),
            _delta(revenue),
            _value(revenue, "year_ago"),
            _value(_find(row.series, "sale_checks")),
            _value(_find(row.series, "average_check")),
            _value(_find(row.series, "items_per_check")),
        )
        for row in retail.stores
        if (revenue := _find(row.series, "revenue"))
    ]
    story.append(
        _table(
            (
                "Магазин",
                "Выручка",
                "Изменение",
                "Год назад",
                "Чеки",
                "Ср. чек",
                "Шт./чек",
            ),
            store_rows,
            (1.55, 0.9, 1.2, 1, 0.6, 0.9, 0.8),
        )
    )
    story.extend(
        (
            *_heading("Итоги розницы"),
            _comparison_table(
                _period_rows(
                    (("Розница", retail.series),),
                    ("revenue", "sale_checks", "average_check", "items_per_check"),
                )
            ),
        )
    )

    chapter("Маркетплейсы")
    market_groups = [(CHANNELS[row.channel], row.series) for row in markets.rows]
    story.extend(
        (
            *_heading("Выручка маркетплейсов"),
            _chart((name, _find(s, "revenue")) for name, s in market_groups),
        )
    )
    story.append(
        _comparison_table(
            _period_rows(
                market_groups,
                (
                    "orders_units",
                    "orders_value",
                    "realized_units",
                    "realization_to_orders",
                    "average_price",
                    "revenue",
                    "rask_operating_profit",
                ),
            )
        )
    )
    for note in sections[SectionId.MARKETPLACES].limitations:
        story.append(_paragraph(limitation_label(note), size=8, color=MUTED))

    chapter("Интернет-магазин, Опт и Золотое яблоко")
    commercial_groups = [(CHANNELS[row.channel], row.series) for row in commercial.rows]
    story.extend(
        (
            *_heading("Выручка"),
            _chart((name, _find(s, "revenue")) for name, s in commercial_groups),
        )
    )
    story.append(
        _comparison_table(
            _period_rows(
                commercial_groups,
                (
                    "revenue",
                    "shipment_documents",
                    "clients",
                    "average_shipment",
                    "revenue_per_client",
                    "units",
                    "top5_share",
                ),
            )
        )
    )

    chapter("Производство и товары")
    areas = [(row.entity.label, row.series) for row in production.areas]
    story.extend(
        (
            *_heading("Выпуск по участкам, шт."),
            _chart(
                (name, _find(s, "output_units", "recorded_output_units"))
                for name, s in areas
            ),
        )
    )
    story.append(
        _comparison_table(
            _period_rows(
                areas,
                (
                    "output_units",
                    "recorded_output_units",
                    "hours",
                    "recorded_hours",
                    "productivity",
                    "recorded_productivity",
                    "estimated_labor",
                    "recorded_labor",
                    "labor_per_item",
                    "recorded_labor_per_item",
                ),
            )
        )
    )
    if any(_find(s, "recorded_output_units") for _, s in areas):
        story.append(
            _paragraph(
                "Выпуск по учтённым строкам охватывает изделия с подтверждённым участком и количеством в штуках.",
                size=8,
                color=MUTED,
            )
        )
    products = [(row.entity.label, row.series) for row in production.retail_online_top]
    story.extend(
        (
            *_heading("Топ товаров Розницы и Интернет-магазина"),
            _chart((name, _find(s, "revenue")) for name, s in products),
        )
    )
    story.append(
        _table(
            ("Товар", "Выручка", "Шт.", "Ранее ₽", "Ранее шт.", "Изменение"),
            (
                (
                    name,
                    _value(revenue),
                    _value(_find(s, "units")),
                    _value(revenue, "previous"),
                    _value(_find(s, "units"), "previous"),
                    _delta(revenue),
                )
                for name, s in products
                if (revenue := _find(s, "revenue"))
            ),
            (2, 1, 0.62, 1, 0.72, 1.13),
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
    for note in dict.fromkeys(map(limitation_label, notes)):
        story.extend((_paragraph(note), Spacer(1, 5)))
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
    doc.build(story, onFirstPage=frame, onLaterPages=frame)
    return output.getvalue()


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
        "onec-lamoda-month": "1С · Ламода",
        "onec-physical-stock": "1С · остатки",
        "owner-calculator": "Калькулятор себестоимости",
        "production-timesheet": "Производственный табель",
        "production-labor-rate": "Ставки производственного труда",
        "production-labor-reference": "Контрольные часы производства",
    }.get(key, key)
