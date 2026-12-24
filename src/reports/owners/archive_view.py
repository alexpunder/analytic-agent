"""Совместимое представление архивных снимков после исключения канала из MVP."""

from src.reports.owners.constants import ChannelId
from src.reports.owners.models import (
    ChannelEconomicsPayload,
    MarketplacesPayload,
    OwnerReport,
    SummaryPayload,
)


def active_report_view(report: OwnerReport) -> OwnerReport:
    retired = ChannelId.LAMODA
    keys = {
        binding.key for binding in report.context.bindings if binding.domain == retired
    }
    has_retired_rows = any(
        isinstance(section.payload, ChannelEconomicsPayload)
        and any(row.channel == retired for row in section.payload.rows)
        for section in report.sections
    )
    if not keys and not has_retired_rows:
        return report
    retired_sources = {
        source.id for source in report.sources if source.binding_key in keys
    }
    sections = []

    def keep(series):
        return all(
            metric.channel != retired and retired_sources.isdisjoint(metric.source_refs)
            for metric in (series.current, series.previous, series.year_ago)
            if metric
        )

    for section in report.sections:
        payload = section.payload
        changes = {}
        if isinstance(payload, ChannelEconomicsPayload):
            changes["rows"] = tuple(
                row for row in payload.rows if row.channel != retired
            )
            changes["cost_audit"] = tuple(
                row for row in payload.cost_audit if row.channel != retired
            )
        if isinstance(payload, MarketplacesPayload):
            changes["expense_series"] = tuple(
                series for series in payload.expense_series if keep(series)
            )
        if isinstance(payload, SummaryPayload):
            for field in (
                "total_channels",
                "missing_revenue_channels",
                "comparable_channels",
                "previous_channels",
                "year_ago_channels",
            ):
                changes[field] = tuple(
                    channel for channel in getattr(payload, field) if channel != retired
                )
            for field in ("series", "comparable_previous", "comparable_year_ago"):
                changes[field] = tuple(
                    series for series in getattr(payload, field) if keep(series)
                )
        section = section.model_copy(
            update={
                "payload": payload.model_copy(update=changes),
                "source_refs": tuple(
                    ref for ref in section.source_refs if ref not in retired_sources
                ),
                "limitations": tuple(
                    note
                    for note in section.limitations
                    if "ламода" not in note.casefold()
                ),
            }
        )
        metrics = {
            metric.id
            for series in section.metric_series()
            for metric in (series.current, series.previous, series.year_ago)
            if metric
        }
        sections.append(
            section.model_copy(
                update={
                    "facts": tuple(
                        fact
                        for fact in section.facts
                        if retired_sources.isdisjoint(fact.source_refs)
                        and all(ref.metric_id in metrics for ref in fact.metrics)
                    ),
                }
            )
        )

    facts = {fact.id for section in sections for fact in section.facts}
    return report.model_copy(
        update={
            "context": report.context.model_copy(
                update={
                    "bindings": tuple(
                        binding
                        for binding in report.context.bindings
                        if binding.key not in keys
                    ),
                }
            ),
            "sources": tuple(
                source for source in report.sources if source.id not in retired_sources
            ),
            "sections": tuple(sections),
            "insights": report.insights.model_copy(
                update={
                    "fact_ids": tuple(
                        fact for fact in report.insights.fact_ids if fact in facts
                    ),
                }
            ),
        }
    )
