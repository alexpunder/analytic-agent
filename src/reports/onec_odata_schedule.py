"""Один запуск планового выпуска из того же источника, что и ручная сводка."""

import sqlite3
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime

from src.integrations.onec.odata import ODataIssue, ODataSettings
from src.reports.onec_odata import (
    ODataWeekReports,
    ODataWeekResult,
    odata_report_scope_key,
)
from src.reports.owners.base import Contract
from src.reports.owners.schedule import WeeklyReportSlot

RunStatus = Literal[
    "waiting", "late", "blocked", "running", "ready", "partial", "failed"
]
RUN_TABLE = """
CREATE TABLE IF NOT EXISTS onec_odata_weekly_releases (
    owner_id TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    week_start TEXT NOT NULL,
    report_id TEXT NOT NULL,
    status TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    issue TEXT,
    PRIMARY KEY (owner_id, scope_key, week_start)
)
"""
RUN_SELECT = """SELECT report_id, status, updated_at, issue FROM onec_odata_weekly_releases
                WHERE owner_id=? AND scope_key=? AND week_start=?"""


class WeeklyReportRelease(Contract):
    slot: WeeklyReportSlot
    status: RunStatus
    report_id: UUID | None = None
    updated_at: AwareDatetime | None = None
    issue: str | None = None


def _result_status(result: ODataWeekResult) -> Literal["ready", "partial", "failed"]:
    if result.report is None:
        return "failed"
    return "ready" if result.report.audit.candidate is not None else "partial"


def _release_from_row(slot: WeeklyReportSlot, row: sqlite3.Row) -> WeeklyReportRelease:
    return WeeklyReportRelease(
        slot=slot,
        status=row["status"],
        report_id=row["report_id"] if row["status"] in {"ready", "partial"} else None,
        updated_at=row["updated_at"],
        issue=row["issue"],
    )


async def run_weekly_report(
    reports: ODataWeekReports, settings: ODataSettings, slot: WeeklyReportSlot
) -> WeeklyReportRelease:
    """Зарезервировать один слот и вернуть состояние того же выпуска при повторе."""
    week_start = slot.period.start
    if not settings.enabled or settings.pilot_week_start != week_start:
        return WeeklyReportRelease(
            slot=slot, status="blocked", issue="week_not_enabled"
        )
    try:
        scope_key = odata_report_scope_key(settings)
    except ODataIssue as exc:
        return WeeklyReportRelease(slot=slot, status="blocked", issue=exc.code)
    key = (reports.owner_id, scope_key, week_start.isoformat())
    report_id = uuid4()
    updated_at = datetime.now(UTC)
    try:
        async with reports.database.connect() as connection:
            await connection.execute(RUN_TABLE)
            acquired = False
            if slot.phase == "due":
                async with connection.execute(
                    """INSERT INTO onec_odata_weekly_releases
                       VALUES (?, ?, ?, ?, 'running', ?, NULL)
                       ON CONFLICT (owner_id, scope_key, week_start) DO NOTHING""",
                    (*key, str(report_id), updated_at.isoformat()),
                ) as cursor:
                    acquired = cursor.rowcount == 1
            async with connection.execute(RUN_SELECT, key) as cursor:
                row = await cursor.fetchone()
            await connection.commit()
        if row is None:
            if slot.phase == "due":
                return WeeklyReportRelease(
                    slot=slot, status="failed", issue="local_storage"
                )
            return WeeklyReportRelease(slot=slot, status=slot.phase)
        if row["status"] != "running":
            return _release_from_row(slot, row)
        report_id = UUID(row["report_id"])
        if acquired:
            result = await reports.collect(settings, week_start, report_id=report_id)
        else:
            # После сбоя между записью снимка и отметкой выпуска повтор
            # восстанавливает состояние из архива без нового обращения к 1С.
            report = await reports.get(str(report_id))
            if report is None:
                return WeeklyReportRelease(
                    slot=slot, status="running", updated_at=row["updated_at"]
                )
            result = ODataWeekResult(report=report)
        status = _result_status(result)
        issue = result.issue
        if status == "partial":
            issue = "report_incomplete"
        elif status == "failed" and issue is None:
            issue = "collection_failed"
        updated_at = datetime.now(UTC)
        async with reports.database.connect() as connection:
            await connection.execute(
                """UPDATE onec_odata_weekly_releases
                   SET status=?, updated_at=?, issue=?
                   WHERE owner_id=? AND scope_key=? AND week_start=? AND status='running'""",
                (status, updated_at.isoformat(), issue, *key),
            )
            async with connection.execute(RUN_SELECT, key) as cursor:
                row = await cursor.fetchone()
            await connection.commit()
        if row is None:
            return WeeklyReportRelease(
                slot=slot, status="failed", issue="local_storage"
            )
        return _release_from_row(slot, row)
    except (OSError, sqlite3.Error, RuntimeError):
        return WeeklyReportRelease(slot=slot, status="failed", issue="local_storage")
