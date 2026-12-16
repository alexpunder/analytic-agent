"""Проверки границ blueprint: точность, совместимость и ссылки без API/LLM."""

import json
from datetime import UTC, date, datetime, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from src.reports.owners.blueprint import build_periods, create_empty_report
from src.reports.owners.constants import SECTION_ORDER, ChannelId, Unit
from src.reports.owners.models import (
    ChannelEconomicsPayload,
    ChannelRow,
    InsightSelection,
    MetricRef,
    MetricSeries,
    OwnerReport,
    OwnerReportRequest,
    ProviderResult,
    ReportFact,
    ReportMetric,
    SourceRef,
    SummaryPayload,
    WeekPeriod,
)
from src.reports.owners.policies import EffectiveRule, ReportPolicy, load_demo_policy
from src.reports.owners.scenarios import (
    INVOCATION_ADAPTER,
    SCENARIOS,
    ScenarioDefinition,
    available_scenarios,
)


@pytest.fixture
def empty_report():
    return create_empty_report(
        OwnerReportRequest(week_start="2026-11-30"),
        owner_id="owner",
        report_id="report",
        created_at=datetime(2026, 12, 16, tzinfo=UTC),
    )


@pytest.fixture
def metric(empty_report):
    return ReportMetric(
        id="revenue-current",
        definition_id="revenue",
        value="1200.01",
        unit=Unit.MONEY,
        currency="RUB",
        period=empty_report.context.periods.current,
        methodology_version="demo-v1",
        channel=ChannelId.WB,
        data_status="complete",
        source_refs=("source",),
    )


@pytest.fixture
def populated_report(empty_report, metric):
    """Минимальный раздел с числом и полной цепочкой владения/источника."""
    doc = empty_report.model_dump(mode="json")
    doc["context"]["bindings"] = [
        {"key": "wb", "provider": "wb_mock", "scope_id": "cabinet", "mode": "mock"}
    ]
    doc["sources"] = [
        {
            "id": "source",
            "binding_key": "wb",
            "owner_id": "owner",
            "scope_id": "cabinet",
            "mode": "mock",
            "origin": "computed_from_mock",
            "snapshot_id": "snapshot",
            "period": metric.period.model_dump(mode="json"),
            "retrieved_at": "2026-12-16T10:00:00Z",
            "adapter_version": "adapter-v1",
            "methodology_version": "source-v1",
            "data_status": "complete",
        }
    ]
    doc["data_status"] = "partial"
    section = doc["sections"][0]
    section.update(
        status="ready", data_status="complete", source_refs=["source"], limitations=[]
    )
    section["payload"]["series"] = [{"current": metric.model_dump(mode="json")}]
    section["facts"] = [
        {
            "id": "fact",
            "kind": "observation",
            "title": "Выручка WB",
            "metrics": [{"metric_id": metric.id}],
            "source_refs": ["source"],
        }
    ]
    doc["insights"] = {"fact_ids": ["fact"]}
    return OwnerReport.model_validate(doc)


def test_empty_blueprint_roundtrip_and_explicit_missing(empty_report):
    assert (
        OwnerReport.model_validate_json(empty_report.model_dump_json()) == empty_report
    )
    assert tuple(s.id for s in empty_report.sections) == SECTION_ORDER
    assert all(
        s.payload.kind == s.id and s.limitations and not s.metric_series()
        for s in empty_report.sections
    )
    assert (
        empty_report.status == "pending" and empty_report.data_status == "unavailable"
    )
    assert not empty_report.sources and not empty_report.business_verified
    assert (
        empty_report.context.policy.demo_only and not empty_report.context.policy.rules
    )
    assert (
        empty_report.context.methodology_version != empty_report.context.policy.version
    )


def test_exact_number_roundtrip(populated_report):
    raw = populated_report.model_dump_json()
    assert '"1200.01"' in raw
    assert OwnerReport.model_validate_json(raw) == populated_report


@pytest.mark.parametrize(
    "value", [1.01, True, float("nan"), "NaN", "Infinity", "-Infinity"]
)
def test_inexact_or_nonfinite_numbers_rejected(metric, value):
    doc = metric.model_dump()
    doc["value"] = value
    with pytest.raises(ValidationError):
        ReportMetric.model_validate(doc)


def test_json_float_also_rejected(metric):
    doc = metric.model_dump(mode="json")
    doc["value"] = 1.01
    with pytest.raises(ValidationError):
        ReportMetric.model_validate_json(json.dumps(doc))


def test_missing_value_requires_reason_and_never_uses_zero(metric):
    doc = metric.model_dump()
    doc.update(data_status="unavailable", value=None)
    with pytest.raises(ValidationError):
        ReportMetric.model_validate(doc)
    doc["reason"] = "Нет себестоимости"
    assert ReportMetric.model_validate(doc).value is None
    doc["value"] = 0
    with pytest.raises(ValidationError):
        ReportMetric.model_validate(doc)
    doc.update(data_status="complete", value=0)
    assert ReportMetric.model_validate(doc).value == Decimal(0)


@pytest.mark.parametrize(
    "change", [{"currency": None}, {"unit": "item"}, {"definition_id": "invented"}]
)
def test_metric_definition_and_currency(metric, change):
    with pytest.raises(ValidationError):
        ReportMetric.model_validate(metric.model_dump() | change)


@pytest.mark.parametrize(
    "change",
    [{"currency": "USD"}, {"methodology_version": "different"}, {"channel": "ozon"}],
)
def test_incompatible_series_rejected(metric, empty_report, change):
    previous = ReportMetric.model_validate(
        metric.model_dump()
        | {"id": "previous", "period": empty_report.context.periods.previous}
        | change
    )
    with pytest.raises(ValidationError):
        MetricSeries(current=metric, previous=previous)


def test_incompatible_period_rejected(metric):
    previous = ReportMetric.model_validate(metric.model_dump() | {"id": "previous"})
    with pytest.raises(ValidationError):
        MetricSeries(current=metric, previous=previous)


def test_channel_cannot_mix_currencies(metric):
    other = ReportMetric.model_validate(
        metric.model_dump() | {"id": "dollars", "currency": "USD"}
    )
    with pytest.raises(ValidationError):
        ChannelRow(
            channel=ChannelId.WB,
            series=(MetricSeries(current=metric), MetricSeries(current=other)),
        )
    with pytest.raises(ValidationError):
        ChannelEconomicsPayload(
            rows=(ChannelRow(channel=ChannelId.WB), ChannelRow(channel=ChannelId.WB))
        )


@pytest.mark.parametrize(
    "week", ["2026-12-01", "2026-11-30T00:00:00", True, 1795996800]
)
def test_ambiguous_dates_rejected(week):
    with pytest.raises(ValidationError):
        OwnerReportRequest(week_start=week)


def test_closed_week_and_moscow_clock():
    req = OwnerReportRequest(week_start="2026-11-30")
    with pytest.raises(ValueError, match="завершённая"):
        build_periods(req, as_of=date(2026, 12, 6))
    # В UTC ещё воскресенье, в отчётном поясе уже понедельник.
    report = create_empty_report(
        req, owner_id="owner", created_at=datetime(2026, 12, 6, 22, tzinfo=UTC)
    )
    assert report.context.periods.current.end == date(2026, 12, 6)
    with pytest.raises(ValueError, match="пояс"):
        create_empty_report(req, owner_id="owner", created_at=datetime(2026, 12, 7))


def test_iso_year_and_week53():
    normal = build_periods(
        OwnerReportRequest(week_start="2025-12-29"), as_of=date(2026, 12, 16)
    )
    assert normal.year_ago.start == date(2024, 12, 30)  # ISO 2026-W01 → 2025-W01
    rare = build_periods(
        OwnerReportRequest(week_start="2020-12-28"), as_of=date(2021, 1, 4)
    )
    assert rare.year_ago is None and "53" in rare.year_ago_reason
    without = build_periods(
        OwnerReportRequest(week_start="2026-11-30", include_yoy=False),
        as_of=date(2026, 12, 16),
    )
    assert without.year_ago is None and without.year_ago_reason


@pytest.mark.parametrize(
    "defect",
    [
        "source_duplicate",
        "metric_duplicate",
        "section_duplicate",
        "unknown_fact",
        "unknown_metric",
        "wrong_owner",
        "wrong_scope",
        "wrong_mode",
        "wrong_period",
        "partial_source",
        "false_completeness",
        "premature_ready",
    ],
)
def test_report_rejects_broken_links_and_scope(populated_report, defect):
    doc = populated_report.model_dump(mode="json")
    if defect == "source_duplicate":
        doc["sources"].append(doc["sources"][0])
    elif defect == "metric_duplicate":
        doc["sections"][0]["payload"]["series"] *= 2
    elif defect == "section_duplicate":
        doc["sections"][1] = doc["sections"][0]
    elif defect == "unknown_fact":
        doc["insights"]["fact_ids"] = ["missing"]
    elif defect == "unknown_metric":
        doc["sections"][0]["facts"][0]["metrics"][0]["metric_id"] = "missing"
    elif defect == "wrong_owner":
        doc["sources"][0]["owner_id"] = "another"
    elif defect == "wrong_scope":
        doc["sources"][0]["scope_id"] = "another"
    elif defect == "wrong_mode":
        doc["sources"][0].update(mode="live", origin="computed_from_live")
    elif defect == "wrong_period":
        doc["sources"][0]["period"]["start"] = "2026-12-01"
    elif defect == "partial_source":
        doc["sources"][0].update(data_status="partial", limitations=["Нет страницы"])
    elif defect == "false_completeness":
        doc["data_status"] = "complete"
    else:
        doc["status"] = "ready"
    with pytest.raises(ValidationError):
        OwnerReport.model_validate(doc)


def test_partial_ready_is_valid(populated_report):
    doc = populated_report.model_dump(mode="json")
    doc["status"] = "ready"
    for section in doc["sections"]:
        section["status"] = "ready"
    report = OwnerReport.model_validate(doc)
    assert report.status == "ready" and report.data_status == "partial"


def test_context_rejects_mixed_modes_and_unrequested_periods(empty_report):
    context_type = type(empty_report.context)
    doc = empty_report.context.model_dump(mode="json")
    doc["bindings"] = [
        {"key": "bad", "provider": "mock", "scope_id": "base", "mode": "live"}
    ]
    with pytest.raises(ValidationError):
        context_type.model_validate(doc)
    doc = empty_report.context.model_dump(mode="json")
    doc["request"]["include_yoy"] = False
    with pytest.raises(ValidationError):
        context_type.model_validate(doc)
    doc = empty_report.context.model_dump(mode="json")
    doc["mode"] = "live"
    with pytest.raises(ValidationError):
        context_type.model_validate(doc)


def test_reference_input_is_explicit_and_needs_no_transaction_period(populated_report):
    source = populated_report.sources[0].model_dump()
    source["period"] = None
    with pytest.raises(ValidationError):
        SourceRef.model_validate(source)
    source["kind"] = "reference"
    assert SourceRef.model_validate(source).period is None


def test_duplicate_fact_ids_and_unknown_section_source(populated_report):
    doc = populated_report.model_dump(mode="json")
    doc["sections"][0]["facts"] *= 2
    with pytest.raises(ValidationError):
        OwnerReport.model_validate(doc)
    doc = populated_report.model_dump(mode="json")
    doc["sections"][0]["source_refs"] = ["missing"]
    with pytest.raises(ValidationError):
        OwnerReport.model_validate(doc)


def test_provider_cannot_hide_missing_data(populated_report):
    source = populated_report.sources[0]
    with pytest.raises(ValidationError):
        ProviderResult[SummaryPayload](source=source)
    data = SummaryPayload()
    assert ProviderResult[SummaryPayload](source=source, data=data).data == data
    unavailable = SourceRef.model_validate(
        source.model_dump()
        | {
            "origin": "unavailable",
            "data_status": "unavailable",
            "limitations": ["Источник недоступен"],
        }
    )
    with pytest.raises(ValidationError):
        ProviderResult[SummaryPayload](source=unavailable, data=data)
    assert ProviderResult[SummaryPayload](source=unavailable).data is None


def test_policies_dated_and_no_silent_business_constants():
    policy = load_demo_policy()
    rule = EffectiveRule(
        id="rule",
        target="cost",
        source_basis="explicit-demo",
        value="1.05",
        unit="ratio",
        effective_from="2026-11-01",
        effective_to="2026-11-30",
        rationale="Только тест",
    )
    assert ReportPolicy.model_validate(
        policy.model_dump() | {"rules": [rule]}
    ).rules == (rule,)
    overlap = EffectiveRule.model_validate(
        rule.model_dump()
        | {
            "id": "overlap",
            "effective_from": "2026-11-30",
            "effective_to": "2026-12-31",
        }
    )
    with pytest.raises(ValidationError, match="Пересекающиеся"):
        ReportPolicy.model_validate(policy.model_dump() | {"rules": [rule, overlap]})
    with pytest.raises(ValidationError):
        EffectiveRule.model_validate(rule.model_dump() | {"effective_to": "2026-10-01"})


@pytest.mark.parametrize("scenario", ["owners_weekly", "wb_weekly", "retail_stores"])
def test_catalogue_typed_invocations(scenario):
    invocation = INVOCATION_ADAPTER.validate_python(
        {
            "scenario_id": scenario,
            "origin": "task_card",
            "parameters": {"week_start": "2026-11-30"},
        }
    )
    assert (
        INVOCATION_ADAPTER.validate_json(INVOCATION_ADAPTER.dump_json(invocation))
        == invocation
    )
    with pytest.raises(ValidationError):
        INVOCATION_ADAPTER.validate_python(
            {
                "scenario_id": scenario,
                "origin": "task_card",
                "parameters": {"week_start": "2026-11-30", "owner_id": "hijack"},
            }
        )


def test_catalogue_does_not_grant_tools_or_accept_arbitrary_parameters():
    assert available_scenarios(frozenset()) == ()
    available = available_scenarios(frozenset({"get_wb_summary"}))
    assert [s.id for s in available] == ["wb_weekly"]
    assert len({s.id for s in SCENARIOS}) == 3
    with pytest.raises(ValidationError):
        ScenarioDefinition.model_validate(
            SCENARIOS[0].model_dump() | {"request_kind": "wb_summary"}
        )
    for params in (
        {},
        {"week_start": "2026-11-30", "demo_scenario": "zero_base"},
        {"week_start": "2026-11-30", "limit": 100},
    ):
        with pytest.raises(ValidationError):
            INVOCATION_ADAPTER.validate_python(
                {"scenario_id": "wb_weekly", "origin": "chat", "parameters": params}
            )


def test_schema_describes_seven_discriminated_payloads():
    schema = OwnerReport.model_json_schema()
    variants = schema["$defs"]["SectionResult"]["properties"]["payload"][
        "discriminator"
    ]["mapping"]
    assert set(variants) == set(SECTION_ORDER)
    value_schema = schema["$defs"]["ReportMetric"]["properties"]["value"]
    assert '"integer"' in json.dumps(value_schema) and '"number"' not in json.dumps(
        value_schema
    )
    assert set(INVOCATION_ADAPTER.json_schema()["discriminator"]["mapping"]) == {
        s.id for s in SCENARIOS
    }
