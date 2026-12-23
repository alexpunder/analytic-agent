"""HTML-представление сохранённого демонстрационного отчёта для письма."""

from html import escape
from zoneinfo import ZoneInfo

from src.reports.formatting import exact_label, unit_label
from src.reports.owners.constants import METRIC_SPECS, TIMEZONE
from src.reports.owners.models import (
    MethodologyPayload,
    MonthPeriod,
    OwnerReport,
    ReportMetric,
    ReportPeriod,
    RetailPayload,
    SummaryPayload,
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
REPORT_STYLE = """
body { font: 10pt/1.35 Arial, "DejaVu Sans", sans-serif; color: #17283e; }
h1 { font-size: 24pt; margin: 0 0 8px; }
h2 { font-size: 16pt; margin: 1.4em 0 8px; }
p { margin: 6px 0; }
.notice { border-left: 4px solid #9a5c14; padding-left: 8px; }
table { width: 100%; border-collapse: collapse; margin: 10px 0; font-size: 9pt; }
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


def period_label(period: ReportPeriod) -> str:
    """Показать границы сохранённого периода и признак неполного месяца."""
    label = f"{period.start:%d.%m.%Y} — {period.end:%d.%m.%Y}"
    return (
        f"{label} · неполный месяц"
        if isinstance(period, MonthPeriod) and period.kind == "month" and period.partial
        else f"{label} · неполный период"
        if isinstance(period, MonthPeriod) and period.partial
        else label
    )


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


def render_report_html(report: OwnerReport, report_url: str) -> str:
    """Развернуть семь сохранённых разделов в локальный HTML без сборки и пересчёта."""
    sections = []
    monthly = isinstance(report.context.periods.current, MonthPeriod)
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
                report.context.periods.current.title if monthly else "Неделя",
                "Ранее" if monthly else "Неделей ранее",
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
                (
                    "В сравнении с предыдущим периодом"
                    if monthly
                    else "В сравнении с предыдущей неделей",
                    payload.previous_channels,
                ),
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
                    "Сопоставимые магазины к предыдущему периоду"
                    if monthly
                    else "Сопоставимые магазины к предыдущей неделе",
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
        sections.append(
            f"<section><h2>{escape(section.title)}</h2>"
            f"<p>{DATA_STATES[section.data_status]}</p>{details}{table}"
            f"{_list(tuple(map(limitation_label, section.limitations)))}"
            "</section>"
        )
    created = report.created_at.astimezone(ZoneInfo(TIMEZONE))
    return (
        '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
        '<meta http-equiv="Content-Security-Policy" '
        "content=\"default-src 'none'; style-src 'unsafe-inline'\">"
        f"<title>Отчёт руководителя</title><style>{REPORT_STYLE}</style></head>"
        "<body><h1>Отчёт руководителя</h1>"
        f"<p>{period_label(report.context.periods.current)} · версия {report.revision}</p>"
        f"<p>Сформировано {created:%d.%m.%Y %H:%M} (Москва) · снимок {escape(report.id)}</p>"
        f'<p class="notice">{DEMO_NOTICE if report.context.mode == "mock" else "Сохранённый рабочий отчёт."} {DATA_STATES[report.data_status]}.</p>'
        f'<p><a href="{escape(report_url)}">Открыть отчёт в приложении и задать вопрос</a></p>'
        f"{''.join(sections)}</body></html>"
    )
