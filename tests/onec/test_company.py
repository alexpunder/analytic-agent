"""Общая сумма невозможна без определения/валюты/покрытия; прибыль не угадывается."""

from decimal import Decimal

import pytest
from pydantic import ValidationError

from src.analytics.company import (
    RevenueBlock,
    SKUCorrespondence,
    comparable_company,
    compose_company,
)
from src.analytics.contracts import AnalysisPeriod

PERIOD = AnalysisPeriod(start="2026-11-30", end="2026-12-06")


def block(channel, value="100", ids=None, **kwargs):
    return RevenueBlock(
        channel=channel,
        source_id=channel,
        period=PERIOD,
        currency="RUB",
        definition_id="demo-net",
        status="complete",
        revenue=value,
        economic_event_ids=ids,
        **kwargs,
    )


def test_unknown_overlap_and_missing_channels():
    assert compose_company([block("retail")], PERIOD).selected_channels_revenue is None
    overlapped = compose_company(
        [block("retail", ids=("same",)), block("wb", ids=("same",))], PERIOD
    )
    assert "overlapping_economic_events" in overlapped.limitations
    valid = compose_company(
        [block("retail", "100.10", ("a",)), block("wb", "200.20", ("b",))], PERIOD
    )
    assert valid.selected_channels_revenue == Decimal("300.30")
    assert valid.company_revenue is None and valid.profit is None
    assert "ozon" in valid.missing_channels


@pytest.mark.parametrize(
    "patch",
    [
        {"currency": "USD"},
        {"definition_id": "other"},
        {"status": "partial"},
        {"economic_event_ids": None},
        {"period": AnalysisPeriod(start="2026-11-23", end="2026-11-29")},
    ],
)
def test_incompatible_sources_cannot_be_summed(patch):
    second = block("wb", ids=("b",)).model_copy(update=patch)
    assert (
        compose_company(
            [block("retail", ids=("a",)), second], PERIOD
        ).selected_channels_revenue
        is None
    )


def test_comparable_channels_and_explicit_sku_mapping():
    now = compose_company(
        [block("retail", "120", ("a",)), block("wb", "100", ("b",))], PERIOD
    )
    before = compose_company([block("retail", "100", ("old",))], PERIOD)
    assert comparable_company(now, before)["percent"] == 20
    assert comparable_company(now, before)["channels"] == ["retail"]
    with pytest.raises(ValidationError):
        SKUCorrespondence(source_version="v1", onec_to_wb={"sku-a": 1, "sku-b": 1})
    with pytest.raises(ValueError):
        compose_company([block("retail"), block("retail")], PERIOD)


@pytest.mark.anyio
async def test_compose_real_saved_mock_reports_without_network(settings):
    from datetime import date

    from src.integrations.onec.channels import ChannelService
    from src.integrations.onec.retail import RetailService
    from src.integrations.wildberries.config import WBSettings
    from src.integrations.wildberries.service import WBService
    from src.integrations.wildberries.summary import WBWeeklySummaryService
    from src.reports.company import CompanyService
    from src.reports.onec import RetailReportService
    from src.reports.store import WBReportStore
    from src.reports.wb import WBReportService

    owner = "test-owner"
    week = date(2026, 11, 30)
    retail = RetailService(settings, owner)
    retail_report = await RetailReportService(retail).create(week)
    channels = ChannelService(settings, owner)
    ids = {
        c: (await channels.collect(c, week)).snapshot_id
        for c in ("online", "wholesale", "golden_apple")
    }
    wb = WBSettings(
        _env_file=None,
        enabled=True,
        mode="mock",
        db_path=settings.db_path.parent / "wb.sqlite3",
    )
    wb_report = await WBReportService(
        WBWeeklySummaryService(WBService(wb, owner)),
        WBReportStore(wb.database_path, owner, wb.account_id, "mock"),
    ).create(week)
    service = CompanyService(retail, wb)
    unknown = await service.from_saved(
        retail_report.report_id, ids, wb_report.report_id
    )
    assert unknown.selected_channels_revenue is None
    coverage = {
        c: (f"synthetic-event-{c}",)
        for c in ("retail", "online", "wholesale", "golden_apple", "wb")
    }
    result = await service.from_saved(
        retail_report.report_id, ids, wb_report.report_id, coverage
    )
    assert result.selected_channels_revenue is not None
    assert result.company_revenue is None and result.cost is None
    assert await service.get(result.summary_id) == result
    other = CompanyService(RetailService(settings, "other"), wb)
    assert await other.get(result.summary_id) is None
