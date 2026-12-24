"""Версии отчёта и повторное открытие без модели, API и расчёта."""

from datetime import date
from pathlib import Path

import pytest

from src.integrations.onec.retail import RetailService
from src.reports.onec import RetailReportService


@pytest.mark.anyio
async def test_report_versions_scope_and_reopen(settings, monkeypatch):
    service = RetailReportService(RetailService(settings, "test-owner"))
    first = await service.create(date(2026, 11, 30), include_yoy=True)
    second = await service.create(
        date(2026, 11, 30), include_yoy=True, parent_id=first.report_id
    )
    assert second.revision == first.revision + 1 and second.parent_id == first.report_id
    assert second.summary.current.source_id != first.summary.current.source_id
    assert len(first.charts) == 5 and "1600.10" in first.markdown

    async def forbidden(*args, **kwargs):
        raise AssertionError("Открытие вызвало расчёт")

    monkeypatch.setattr(service.retail, "collect", forbidden)
    assert (
        await service.get(first.report_id)
    ).model_dump_json() == first.model_dump_json()
    assert (
        await RetailReportService(RetailService(settings, "other")).get(first.report_id)
        is None
    )
    settings.mode = "live"
    assert (
        await RetailReportService(RetailService(settings, "test-owner")).get(
            first.report_id
        )
        is None
    )


@pytest.mark.anyio
async def test_report_unavailable_and_failed(settings):
    service = RetailReportService(RetailService(settings, "test-owner"))
    report = await service.create(date(2026, 11, 16))
    assert report.summary.current.status == "unavailable"
    assert not report.charts
    settings.enabled = False
    with pytest.raises(ValueError):
        await service.create(date(2026, 11, 30))
    assert (await service.recent())[0]["status"] == "failed"
