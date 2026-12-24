"""Подписи в отчётах, ответах и письмах."""

from src.reports.formatting import exact_label, unit_label
from src.reports.owners.models import MonthPeriod, ReportMetric, ReportPeriod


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
