"""matched касается выбранных demo-итогов, а не прав или готовности реальной УНФ."""

from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from src.integrations.onec.retail import RetailService
from src.reports.onec import RetailReportService
from src.reports.onec_reconciliation import (
    OneCControlTotals,
    onec_preflight,
    reconcile_onec_report,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
async def report(settings):
    return await RetailReportService(RetailService(settings, "test-owner")).create(
        date(2026, 11, 30)
    )


def control(report):
    return OneCControlTotals(
        database_id=report.summary.database_id,
        mode="mock",
        period=report.summary.current.period,
        timezone="Europe/Moscow",
        methodology_version="onec-retail-demo-v1",
        source_name="demo-independent",
        metrics=(
            {
                "id": "revenue",
                "unit": "RUB",
                "value": "1600.10",
                "definitions_match": True,
            },
        ),
    )


async def test_exact_match_and_tolerance(report):
    ref = control(report)
    result = reconcile_onec_report(report, ref)
    assert result["status"] == "matched" and not result["full_business_acceptance"]
    assert not result["source_access_tested"]
    altered = ref.metrics[0].model_copy(update={"value": Decimal("1600.11")})
    assert (
        reconcile_onec_report(report, ref.model_copy(update={"metrics": (altered,)}))[
            "status"
        ]
        == "mismatch"
    )
    tolerated = altered.model_copy(update={"tolerance": Decimal("0.01")})
    assert (
        reconcile_onec_report(report, ref.model_copy(update={"metrics": (tolerated,)}))[
            "status"
        ]
        == "matched"
    )


@pytest.mark.parametrize(
    "patch",
    [{"mode": "live"}, {"database_id": "other"}, {"methodology_version": "other"}],
)
async def test_wrong_context_not_comparable(report, patch):
    assert (
        reconcile_onec_report(report, control(report).model_copy(update=patch))[
            "status"
        ]
        == "not_comparable"
    )


async def test_unknown_definition_unit_and_float_rejected(report):
    ref = control(report)
    item = ref.metrics[0].model_copy(update={"definitions_match": False})
    assert (
        reconcile_onec_report(report, ref.model_copy(update={"metrics": (item,)}))[
            "status"
        ]
        == "not_comparable"
    )
    raw = ref.model_dump(mode="json")
    raw["metrics"][0]["value"] = 0.1
    with pytest.raises(ValidationError):
        OneCControlTotals.model_validate(raw)


async def test_preflight_has_no_secrets(settings):
    settings.access_token = "SECRET"
    result = onec_preflight(settings)
    assert result["token_present"] and "SECRET" not in str(result)
    assert not result["retail_live_available"]
