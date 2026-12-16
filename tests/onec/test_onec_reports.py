"""Версии отчёта и повторное открытие без модели, API и расчёта."""

from datetime import date
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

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


def test_streamlit_report_rerun(monkeypatch):
    monkeypatch.setenv("ONEC_ENABLED", "true")
    app = AppTest.from_file(
        Path(__file__).resolve().parents[2] / "src/main.py", default_timeout=20
    ).run()
    app.sidebar.radio[0].set_value("Отчёты 1С").run()
    next(b for b in app.button if b.label == "Сформировать отчёт 1С").click().run()
    assert not app.exception
    assert len(app.get("plotly_chart")) > 0 and len(app.metric) == 4
    assert "1600.10" in "\n".join(m.value for m in app.markdown)
    opened = app.session_state.onec_open_report

    def forbidden(*args, **kwargs):
        raise AssertionError("Rerun начал сбор")

    monkeypatch.setattr(RetailService, "collect", forbidden)
    app.run()
    assert not app.exception and app.session_state.onec_open_report == opened
