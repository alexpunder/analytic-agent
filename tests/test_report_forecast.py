from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from src.agent.runtime import create_runtime
from src.analytics.demand_history import (
    DemandCoverage,
    DemandHistoryInput,
    DemandMovement,
)
from src.core.config import AppSettings
from src.integrations.marketplaces.config import MarketplaceSettings
from src.integrations.onec.odata import ODataSettings
from src.integrations.onec.odata_planning import PlanningProfile
from src.integrations.wildberries.config import WBSettings
from src.reports.onec_odata import ODataWeekReports, odata_report_scope_key
from src.reports.owners.discussion import discussion_tools
from src.reports.owners.hybrid import HybridWeekService
from src.reports.owners.hybrid_sections import build_hybrid_report
from src.reports.owners.models import OwnerReportRequest
from src.reports.report_forecast import report_forecasts


@pytest.mark.anyio
async def test_report_forecast_keeps_cutoff_actuals_owner_and_exact_version(
    tmp_path, monkeypatch
):
    settings = AppSettings(
        _env_file=None,
        owner_id="pilot",
        owner_reports_db_path=tmp_path / "owners.sqlite3",
        memory_db_path=tmp_path / "memory.sqlite3",
    )
    onec = ODataSettings(
        _env_file=None,
        enabled=True,
        web_url="https://onec.example.test/base/",
        username="read",
        password="fixture",
    )
    item = UUID(int=1)
    profile = PlanningProfile(
        organizations=(UUID(int=2),),
        demand_items=(item,),
        publication_scope=odata_report_scope_key(onec),
    )
    sku = f"{item}:{UUID(int=0)}"
    cutoff = date(2026, 6, 1)
    archive = report_forecasts(settings)
    service = HybridWeekService(
        archive.archive,
        ODataWeekReports(archive.database, settings.owner_id),
        onec=onec,
        wb=WBSettings(_env_file=None),
        marketplace=MarketplaceSettings(_env_file=None),
    )
    context = service._context(
        OwnerReportRequest(week_start=cutoff - timedelta(weeks=1)), None
    )
    claim = await archive.archive.claim(context, parent=None)
    report_id = claim.run.id
    src = service._source(
        context,
        "retail-odata",
        context.periods.current,
        snapshot_id="fixture",
    )
    await archive.archive.finish(
        claim.run,
        build_hybrid_report(
            context,
            report_id=report_id,
            created_at=claim.run.created_at,
            sources=(src,),
            observations=(),
        ),
    )
    captured = datetime(2026, 12, 21, 12, tzinfo=UTC)
    target = date(2026, 10, 5)

    def history(start, end, amount):
        days = tuple(start + timedelta(weeks=n) for n in range((end - start).days // 7))
        return DemandHistoryInput(
            source_revision="fixture",
            captured_at=captured,
            mode="observed",
            channel="retail",
            skus=(sku,),
            labels={sku: "Свеча"},
            start=start,
            end_exclusive=end,
            movements=tuple(
                DemandMovement(
                    row_id=str(day), sku=sku, day=day, kind="sale", units=amount
                )
                for day in days
            ),
            complete_weeks=tuple(
                DemandCoverage(sku=sku, week_start=day) for day in days
            ),
        )

    read = AsyncMock(
        side_effect=[
            history(cutoff - timedelta(weeks=4), cutoff, 5),
            history(target, target + timedelta(weeks=2), 99),
        ]
    )
    monkeypatch.setattr("src.reports.report_forecast.read_odata_demand_history", read)
    saved = await archive.create(
        report_id, onec, profile, history_weeks=4, horizon_weeks=2, target_start=target
    )
    forecast_id = saved.forecast.forecast_id
    assert saved.forecast.cutoff.availability == "retrospective"
    assert read.await_args_list[0].args[3] == cutoff
    assert read.await_args_list[1].args[2] == target
    by_method = {series.method: series for series in saved.forecast.series}
    assert by_method["mean_4"].points[0].predicted_units == 5
    assert by_method["mean_4"].points[0].actual_units == 99
    assert by_method["seasonal_naive"].points[0].predicted_units is None
    assert await archive.get(report_id, forecast_id) == saved
    assert await archive.get("other-report", forecast_id) is None
    other_owner = settings.model_copy(update={"owner_id": "other-owner"})
    assert await report_forecasts(other_owner).get(report_id, forecast_id) is None
    [task] = discussion_tools(
        create_runtime(settings), report_id, forecast_id
    ).definitions
    view = await task.function(
        metric="forecast",
        dimension="Свеча",
        forecast_method="mean_4",
        forecast_week=target,
    )
    assert view.run.id == report_id
    assert len(view.facts) == 1
    assert forecast_id in view.facts[0].source_refs
    assert "Прогноз 5 шт.; факт 99 шт." in view.facts[0].text
    assert read.await_count == 2
