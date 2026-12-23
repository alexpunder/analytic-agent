"""Локальные версии прогноза розницы, связанные со снимком недельного отчёта."""

import asyncio
from datetime import date, datetime, timedelta
from pathlib import Path

from pydantic import AwareDatetime

from src.analytics.demand_forecast import DemandForecast, build_demand_forecast
from src.analytics.demand_history import DemandHistoryInput
from src.analytics.wb_weekly import MOSCOW
from src.core.config import AppSettings
from src.integrations.onec.odata import ODataIssue, ODataSettings
from src.integrations.onec.odata_demand import read_odata_demand_history
from src.integrations.onec.odata_planning import PlanningProfile
from src.reports.onec_odata import odata_report_scope_key
from src.reports.owners.base import ID, Contract
from src.reports.owners.hybrid import hybrid_archive
from src.reports.owners.models import WeekPeriod
from src.storage.sqlite import SQLiteDatabase

QUERY_KEY = "forecast_report"
WEEK = timedelta(weeks=1)
SCHEMA = """
CREATE TABLE IF NOT EXISTS report_demand_forecasts (
    owner_id TEXT NOT NULL,
    report_id TEXT NOT NULL,
    forecast_id TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    forecast TEXT NOT NULL,
    history TEXT NOT NULL,
    actuals TEXT,
    PRIMARY KEY (owner_id, report_id, forecast_id)
)
"""


class ReportForecastVersion(Contract):
    forecast_id: ID
    captured_at: AwareDatetime


class ReportDemandForecast(Contract):
    report_id: ID
    forecast: DemandForecast
    history: DemandHistoryInput
    actuals: DemandHistoryInput | None = None


class ReportForecasts:
    """Читать только прогнозы выбранного владельца и сохранять вход для воспроизведения."""

    def __init__(self, path: Path, database: SQLiteDatabase, owner_id: str):
        self.archive = hybrid_archive(path, owner_id)
        self.database = database
        self.owner_id = owner_id

    async def versions(self, report_id: str) -> tuple[ReportForecastVersion, ...]:
        """Перечислить сохранённые версии без чтения 1С."""
        async with self.database.connect() as conn:
            await conn.execute(SCHEMA)
            cursor = await conn.execute(
                """SELECT forecast_id, captured_at FROM report_demand_forecasts
                   WHERE owner_id=? AND report_id=?
                   ORDER BY captured_at DESC, forecast_id DESC LIMIT 50""",
                (self.owner_id, report_id),
            )
            return tuple(
                ReportForecastVersion.model_validate(dict(row))
                for row in await cursor.fetchall()
            )

    async def get(
        self, report_id: str, forecast_id: str
    ) -> ReportDemandForecast | None:
        """Открыть конкретную версию без подмены её более новым расчётом."""
        async with self.database.connect() as conn:
            await conn.execute(SCHEMA)
            cursor = await conn.execute(
                """SELECT forecast, history, actuals FROM report_demand_forecasts
                   WHERE owner_id=? AND report_id=? AND forecast_id=?""",
                (self.owner_id, report_id, forecast_id),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        return ReportDemandForecast(
            report_id=report_id,
            forecast=DemandForecast.model_validate_json(row["forecast"]),
            history=DemandHistoryInput.model_validate_json(row["history"]),
            actuals=DemandHistoryInput.model_validate_json(row["actuals"])
            if row["actuals"]
            else None,
        )

    async def create(
        self,
        report_id: str,
        settings: ODataSettings,
        profile: PlanningProfile,
        *,
        history_weeks: int = 16,
        horizon_weeks: int = 4,
        target_start: date | None = None,
    ) -> ReportDemandForecast:
        """По явному запросу прочитать закрытые продажи, построить и сохранить прогноз."""
        report = await self.archive.get(report_id)
        if (
            report is None
            or report.status != "ready"
            or not isinstance(report.context.periods.current, WeekPeriod)
        ):
            raise ValueError("Нужен готовый недельный отчёт")
        retail = next(
            (b for b in report.context.bindings if b.key == "retail-odata"), None
        )
        scope = odata_report_scope_key(settings)
        if (
            retail is None
            or retail.scope_id != scope
            or profile.publication_scope != scope
            or not profile.demand_items
            or not any(
                source.binding_key == retail.key
                and source.data_status == "complete"
                and source.period is not None
                and source.period.start == report.context.periods.current.start
                and source.period.end == report.context.periods.current.end
                for source in report.sources
            )
        ):
            raise ValueError(
                "Нужны сверенная розница за неделю и товарный профиль той же публикации"
            )
        cutoff = report.context.periods.current.end + timedelta(days=1)
        target = cutoff if target_start is None else target_start
        now = datetime.now(MOSCOW)
        closed = now.date() - timedelta(days=now.weekday())
        if (
            cutoff > closed
            or target < cutoff
            or target.weekday()
            or target - cutoff > 52 * WEEK
            or not 4 <= history_weeks <= 104
            or not 1 <= horizon_weeks <= 26
        ):
            raise ValueError("Выберите допустимые недели истории, начала и горизонта")
        async with asyncio.timeout(420):
            history = await read_odata_demand_history(
                settings,
                frozenset(profile.demand_items),
                cutoff - WEEK * history_weeks,
                cutoff,
                extended=True,
            )
            actuals = None
            actual_end = min(closed, target + WEEK * horizon_weeks)
            if actual_end > target:
                try:
                    actuals = await read_odata_demand_history(
                        settings,
                        frozenset(profile.demand_items),
                        target,
                        actual_end,
                        extended=True,
                    )
                except ODataIssue as exc:
                    if exc.code != "demand_no_retail_movements":
                        raise
        forecast = build_demand_forecast(
            history,
            datetime.now(MOSCOW) if cutoff == closed else cutoff,
            horizon_weeks,
            target_start=target,
            actuals=actuals,
            require_snapshot=cutoff == closed,
        )
        captured = history.capture_time()
        if captured is None:
            raise ValueError("Источник не подтвердил время сбора истории")
        async with self.database.connect() as conn:
            await conn.execute(SCHEMA)
            await conn.execute(
                """INSERT OR IGNORE INTO report_demand_forecasts
                   (owner_id, report_id, forecast_id, captured_at, forecast, history, actuals)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    self.owner_id,
                    report_id,
                    forecast.forecast_id,
                    captured.isoformat(),
                    forecast.model_dump_json(),
                    history.model_dump_json(),
                    actuals.model_dump_json() if actuals is not None else None,
                ),
            )
            await conn.commit()
        return ReportDemandForecast(
            report_id=report_id, forecast=forecast, history=history, actuals=actuals
        )


def report_forecasts(settings: AppSettings) -> ReportForecasts:
    """Использовать существующие локальные базы и идентификатор владельца."""
    return ReportForecasts(
        settings.resolve_path(settings.owner_reports_db_path),
        SQLiteDatabase(settings.resolve_path(settings.memory_db_path)),
        settings.owner_id,
    )
