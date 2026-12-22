"""Печатная версия сохранённого демонстрационного отчёта."""

import subprocess
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from src.reports.formatting import exact_label, unit_label
from src.reports.owners.constants import METRIC_SPECS, TIMEZONE
from src.reports.owners.models import (
    MethodologyPayload,
    OwnerReport,
    ReportMetric,
    RetailPayload,
    SummaryPayload,
    WeekPeriod,
)
from src.reports.owners.presentation import (
    CHANNELS,
    DATA_STATES,
    ORIGINS,
    change_label,
    limitation_label,
    missing_reason,
)

DEMO_NOTICE = "Демонстрационные данные. Бизнес-приёмка не проводилась."
MAX_PDF_BYTES = 4 * 1024 * 1024
PRINT_STYLE = """
@page { size: A4 landscape; margin: 14mm 13mm; }
body { font: 10pt/1.35 Arial, "DejaVu Sans", sans-serif; color: #17283e; }
h1 { font-size: 24pt; margin: 0 0 8px; }
h2 { font-size: 16pt; margin: 0 0 8px; break-after: avoid; }
p { margin: 6px 0; }
.notice { border-left: 4px solid #9a5c14; padding-left: 8px; }
section.report-section { break-before: page; }
table { width: 100%; border-collapse: collapse; margin: 10px 0; font-size: 9pt; }
thead { display: table-header-group; }
tr { break-inside: avoid; }
td, th { text-align: left; vertical-align: top; padding: 5px 6px;
         border-bottom: 1px solid #c7d1dd; overflow-wrap: anywhere; }
th { color: #31465f; }
.metrics { table-layout: fixed; }
.metrics th:nth-child(1), .metrics th:nth-child(2) { width: 14%; }
.metrics th:nth-child(3), .metrics th:nth-child(4), .metrics th:nth-child(6) { width: 8%; }
.metrics th:nth-child(5), .metrics th:nth-child(7) { width: 11%; }
"""
COVERAGE_LABELS = {
    "comparable-previous": "Сопоставимо с прошлой неделей",
    "comparable-year_ago": "Сопоставимо с прошлым годом",
    "stores-previous": "Общие магазины к прошлой неделе",
    "stores-year_ago": "Общие магазины к прошлому году",
}


def period_label(period: WeekPeriod) -> str:
    """Показать границы сохранённого недельного периода."""
    return f"{period.start:%d.%m.%Y} — {period.end:%d.%m.%Y}"


def metric_value(metric: ReportMetric | None) -> str:
    """Показать сохранённое число с единицей или прочерк для неизвестного значения."""
    if metric is None or metric.value is None:
        return "—"
    return f"{exact_label(metric.value)}\u00a0{unit_label(metric.unit, metric.currency)}".rstrip()


def _table(
    headers: tuple[str, ...], rows: list[tuple[str, ...]], *, metrics: bool = False
) -> str:
    if not rows:
        return ""
    head = "".join(f"<th>{escape(title)}</th>" for title in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{escape(cell)}</td>" for cell in row) + "</tr>"
        for row in rows
    )
    css = ' class="metrics"' if metrics else ""
    return f"<table{css}><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _list(items: tuple[str, ...]) -> str:
    return (
        "<ul>" + "".join(f"<li>{escape(text)}</li>" for text in items) + "</ul>"
        if items
        else ""
    )


def render_report_html(report: OwnerReport) -> str:
    """Развернуть семь сохранённых разделов в локальный HTML без сборки и пересчёта."""
    sections = []
    for section in report.sections:
        rows = []
        payload = section.payload
        for series in section.metric_series():
            metric = series.current
            dimension = (
                COVERAGE_LABELS.get(metric.dimension.id, metric.dimension.label)
                if metric.dimension
                else ""
            )
            channel = CHANNELS.get(metric.channel, "")
            rows.append(
                (
                    " · ".join(filter(None, (channel, dimension))),
                    METRIC_SPECS[metric.definition_id][0],
                    metric_value(metric),
                    metric_value(series.previous),
                    change_label(series.previous_change),
                    metric_value(series.year_ago),
                    change_label(series.year_ago_change),
                    missing_reason(metric),
                )
            )
        table = _table(
            (
                "Разрез",
                "Показатель",
                "Неделя",
                "Неделей ранее",
                "Изменение",
                "Годом ранее",
                "Изменение",
                "Ограничение",
            ),
            rows,
            metrics=True,
        )
        details = ""
        if isinstance(payload, SummaryPayload):
            channels = (
                ("В итоге", payload.total_channels),
                ("В сравнении с предыдущей неделей", payload.previous_channels),
                ("В сравнении с прошлым годом", payload.year_ago_channels),
            )
            details = _list(
                tuple(
                    f"{label} — {', '.join(CHANNELS[c] for c in group)}"
                    for label, group in channels
                    if group
                )
            )
        elif isinstance(payload, RetailPayload):
            stores = {row.entity.id: row.entity.label for row in payload.stores}
            groups = (
                (
                    "Сопоставимые магазины к предыдущей неделе",
                    payload.comparable_previous_ids,
                ),
                ("Сопоставимые магазины к прошлому году", payload.comparable_store_ids),
            )
            details = _list(
                tuple(
                    f"{label} — {', '.join(stores[id_] for id_ in group)}"
                    for label, group in groups
                    if group
                )
            )
        elif isinstance(payload, MethodologyPayload):
            details = _table(
                (
                    "Источник",
                    "Период",
                    "Происхождение",
                    "Полнота",
                    "Версия методики",
                    "Снимок",
                ),
                [
                    (
                        source.binding_key,
                        period_label(source.period) if source.period else "Справочник",
                        ORIGINS[source.origin],
                        DATA_STATES[source.data_status],
                        source.methodology_version,
                        source.snapshot_id or "—",
                    )
                    for source in report.sources
                ],
            ) + _list(payload.exclusions)
        section_class = ' class="report-section"' if sections else ""
        sections.append(
            f"<section{section_class}><h2>{escape(section.title)}</h2>"
            f"<p>{DATA_STATES[section.data_status]}</p>{details}{table}"
            f"{_list(tuple(map(limitation_label, section.limitations)))}"
            "</section>"
        )
    created = report.created_at.astimezone(ZoneInfo(TIMEZONE))
    return (
        '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
        '<meta http-equiv="Content-Security-Policy" '
        "content=\"default-src 'none'; style-src 'unsafe-inline'\">"
        f"<title>Отчёт руководителя</title><style>{PRINT_STYLE}</style></head>"
        "<body><h1>Отчёт руководителя</h1>"
        f"<p>{period_label(report.context.periods.current)} · версия {report.revision}</p>"
        f"<p>Сформировано {created:%d.%m.%Y %H:%M} (Москва) · снимок {escape(report.id)}</p>"
        f'<p class="notice">{DEMO_NOTICE} {DATA_STATES[report.data_status]}.</p>'
        f"{''.join(sections)}</body></html>"
    )


def render_report_pdf(report: OwnerReport, browser: Path) -> bytes:
    """Напечатать HTML сохранённого снимка через установленный Chromium или Edge."""
    binary = browser.resolve(strict=True)
    with TemporaryDirectory(prefix="owner-report-print-") as directory:
        root = Path(directory)
        html = root / "report.html"
        pdf = root / "report.pdf"
        html.write_text(render_report_html(report), encoding="utf-8")
        try:
            subprocess.run(
                [
                    str(binary),
                    "--headless",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-background-networking",
                    "--no-pdf-header-footer",
                    f"--user-data-dir={root / 'browser-profile'}",
                    f"--print-to-pdf={pdf}",
                    html.as_uri(),
                ],
                check=True,
                timeout=60,
                capture_output=True,
            )
            with pdf.open("rb") as file:
                body = file.read(MAX_PDF_BYTES + 1)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("Chromium не смог напечатать отчёт в PDF") from exc
    if not body.startswith(b"%PDF-") or len(body) > MAX_PDF_BYTES:
        raise ValueError("Получен некорректный PDF или размер превышает 4 МиБ")
    return body
