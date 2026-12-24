"""Компактная проекция готовых фактов из сохранённого отчёта."""

from typing import Literal

from pydantic import Field

from src.reports.owners.base import ID, Contract, Text
from src.reports.owners.constants import MAX_SOURCES, SectionId
from src.reports.owners.models import OwnerReport, ReportRunRef


class ReportFactView(Contract):
    id: ID
    section: Text
    text: Text
    source_refs: tuple[ID, ...] = Field(max_length=MAX_SOURCES)


class ForecastRef(Contract):
    """Ссылка на точную версию товарного прогноза внутри текущего отчёта."""

    id: ID
    catalog_id: ID
    key: ID


class ProductAction(Contract):
    """Параметры локального действия. Не содержат путей и не дают права на запись."""

    kind: Literal["pdf", "match"]
    catalog_id: ID
    channel: str | None = None
    level: Literal["product", "group", "channel"]
    query: str = Field(default="", max_length=100)


class OwnerReportView(Contract):
    """Ограниченный результат операции; исходные строки и таблицы остаются в SQLite."""

    run: ReportRunRef | None = None
    facts: tuple[ReportFactView, ...] = Field(default=(), max_length=56)
    notice: Text | None = None
    product_action: ProductAction | None = None
    forecast_ref: ForecastRef | None = None
    plan_id: ID | None = None
    show_all: bool = False
    clarification_required: bool = False
    period_required: bool = Field(default=False, exclude_if=lambda value: not value)


def report_view(run: ReportRunRef, report: OwnerReport | None) -> OwnerReportView:
    """Взять наблюдения со ссылками на доступные метрики и известные источники."""
    ref = ReportRunRef(
        id=run.id,
        revision=run.revision,
        status=run.status,
        data_status=run.data_status,
        mode=run.mode,
        period=run.period,
    )
    if report is None:
        return OwnerReportView(run=ref)
    source_ids = {
        source.id for source in report.sources if source.data_status != "unavailable"
    }
    facts = []
    for section in report.sections:
        metric_sources = {
            metric.id: set(metric.source_refs)
            for series in section.metric_series()
            for metric in (series.current, series.previous, series.year_ago)
            if metric is not None and metric.value is not None
        }
        selected = []
        for fact in section.facts:
            if fact.kind != "observation" or not fact.metrics:
                continue
            expected = set().union(
                *(metric_sources.get(link.metric_id, set()) for link in fact.metrics)
            )
            if (
                not expected
                or any(link.metric_id not in metric_sources for link in fact.metrics)
                or expected != set(fact.source_refs)
                or not expected <= source_ids
            ):
                continue
            selected.append(
                ReportFactView(
                    id=fact.id,
                    section=section.title,
                    text=fact.title,
                    source_refs=fact.source_refs,
                )
            )
        facts.extend(selected[: 5 if section.id == SectionId.SUMMARY else 2])
    return OwnerReportView(run=ref, facts=tuple(facts[:15]))
