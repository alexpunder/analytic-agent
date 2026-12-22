"""Один запуск планового выпуска из того же источника, что и ручная сводка."""

import sqlite3
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Literal
from uuid import UUID, uuid4

from aiosqlite import Connection
from pydantic import AwareDatetime, Field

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
MAX_ATTEMPTS = 2
RETRY_DELAY = timedelta(minutes=1)
ATTEMPT_TIMEOUT = timedelta(minutes=5)
RETRYABLE_ISSUES = {"transport", "week_timeout"}
ReleaseKey = tuple[str, str, str]
RUN_TABLE = """
CREATE TABLE IF NOT EXISTS onec_odata_weekly_releases (
    owner_id TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    week_start TEXT NOT NULL,
    report_id TEXT NOT NULL,
    status TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    issue TEXT,
    attempts INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (owner_id, scope_key, week_start)
)
"""
RUN_SELECT = """SELECT report_id, status, updated_at, issue, attempts FROM onec_odata_weekly_releases
                WHERE owner_id=? AND scope_key=? AND week_start=?"""


class WeeklyReportRelease(Contract):
    slot: WeeklyReportSlot
    status: RunStatus
    report_id: UUID | None = None
    latest_ready_report_id: UUID | None = None
    attempts: int = Field(default=0, ge=0)
    updated_at: AwareDatetime | None = None
    issue: str | None = None


def _result_status(result: ODataWeekResult) -> Literal["ready", "partial", "failed"]:
    if result.report is None:
        return "failed"
    return "ready" if result.report.audit.candidate is not None else "partial"


async def _select_run(
    connection: Connection, key: ReleaseKey, *, legacy: bool = False
) -> sqlite3.Row | None:
    query = (
        RUN_SELECT.replace(", attempts", ", 1 AS attempts") if legacy else RUN_SELECT
    )
    async with connection.execute(query, key) as cursor:
        return await cursor.fetchone()


async def _run_columns(connection: Connection) -> set[str]:
    async with connection.execute(
        "PRAGMA table_info(onec_odata_weekly_releases)"
    ) as cursor:
        return {row["name"] for row in await cursor.fetchall()}


async def _prepare_table(connection: Connection) -> None:
    await connection.execute(RUN_TABLE)
    if "attempts" not in await _run_columns(connection):
        await connection.execute(
            "ALTER TABLE onec_odata_weekly_releases ADD COLUMN attempts INTEGER NOT NULL DEFAULT 1"
        )


def _interrupted(row: sqlite3.Row, checked_at: datetime) -> bool:
    return (
        row["status"] == "running"
        and checked_at - datetime.fromisoformat(row["updated_at"]) >= ATTEMPT_TIMEOUT
    )


def _retry_due(row: sqlite3.Row, checked_at: datetime) -> bool:
    if row["attempts"] >= MAX_ATTEMPTS:
        return False
    return _interrupted(row, checked_at) or (
        row["status"] == "failed"
        and row["issue"] in RETRYABLE_ISSUES
        and checked_at - datetime.fromisoformat(row["updated_at"]) >= RETRY_DELAY
    )


async def _claim_run(
    connection: Connection, key: ReleaseKey, slot: WeeklyReportSlot
) -> tuple[sqlite3.Row | None, bool]:
    await connection.execute("BEGIN IMMEDIATE")
    await _prepare_table(connection)
    row = await _select_run(connection, key)
    acquired = False
    checked_at = slot.checked_at.astimezone(UTC)
    if slot.phase == "due":
        if row is None:
            await connection.execute(
                """INSERT INTO onec_odata_weekly_releases
                   (owner_id, scope_key, week_start, report_id, status, updated_at)
                   VALUES (?, ?, ?, ?, 'running', ?)""",
                (*key, str(uuid4()), checked_at.isoformat()),
            )
            acquired = True
        elif _retry_due(row, checked_at):
            await connection.execute(
                """UPDATE onec_odata_weekly_releases SET status='running',
                   attempts=attempts+1, updated_at=?, issue=NULL
                   WHERE owner_id=? AND scope_key=? AND week_start=?""",
                (checked_at.isoformat(), *key),
            )
            acquired = True
    if acquired:
        row = await _select_run(connection, key)
    await connection.commit()
    return row, acquired


def _release_from_row(
    slot: WeeklyReportSlot, row: sqlite3.Row, latest_ready: UUID | None
) -> WeeklyReportRelease:
    interrupted = _interrupted(row, slot.checked_at)
    return WeeklyReportRelease(
        slot=slot,
        status="failed" if interrupted else row["status"],
        report_id=row["report_id"] if row["status"] in {"ready", "partial"} else None,
        latest_ready_report_id=latest_ready,
        attempts=row["attempts"],
        updated_at=row["updated_at"],
        issue="interrupted" if interrupted else row["issue"],
    )


async def read_weekly_release(
    reports: ODataWeekReports, settings: ODataSettings, slot: WeeklyReportSlot
) -> WeeklyReportRelease:
    """Прочитать статус недели из слота и ID сверенного снимка для владельца и OData.

    Settings задают область архива и разрешённую неделю. Чтение не обращается
    к 1С и не резервирует попытку выпуска.
    """
    week_start = slot.period.start
    allowed = settings.enabled and settings.pilot_week_start == week_start
    try:
        scope_key = odata_report_scope_key(settings)
    except ODataIssue as exc:
        return WeeklyReportRelease(
            slot=slot,
            status="blocked",
            issue=exc.code if allowed else "week_not_enabled",
        )
    initial = WeeklyReportRelease(
        slot=slot,
        status="waiting" if allowed else "blocked",
        issue=None if allowed else "week_not_enabled",
    )
    if not reports.database.path.is_file():
        return initial
    key = (reports.owner_id, scope_key, week_start.isoformat())
    try:
        async with reports.database.connect() as connection:
            columns = await _run_columns(connection)
            row = (
                await _select_run(connection, key, legacy="attempts" not in columns)
                if columns
                else None
            )
        latest = await reports.latest_ready_id(scope_key, week_start)
    except (OSError, sqlite3.Error, RuntimeError):
        return WeeklyReportRelease(slot=slot, status="failed", issue="local_storage")
    if row is not None:
        return _release_from_row(slot, row, latest)
    return initial.model_copy(update={"latest_ready_report_id": latest})


async def run_weekly_report(
    reports: ODataWeekReports, settings: ODataSettings, slot: WeeklyReportSlot
) -> WeeklyReportRelease:
    """Зарезервировать один слот и вернуть состояние того же выпуска при повторе."""
    week_start = slot.period.start
    allowed = settings.enabled and settings.pilot_week_start == week_start
    started = monotonic()
    try:
        scope_key = odata_report_scope_key(settings)
    except ODataIssue as exc:
        return WeeklyReportRelease(
            slot=slot,
            status="blocked",
            issue=exc.code if allowed else "week_not_enabled",
        )
    key = (reports.owner_id, scope_key, week_start.isoformat())
    try:
        if not allowed:
            previous = (
                await reports.latest_ready_id(scope_key, week_start)
                if reports.database.path.is_file()
                else None
            )
            return WeeklyReportRelease(
                slot=slot,
                status="blocked",
                issue="week_not_enabled",
                latest_ready_report_id=previous,
            )
        async with reports.database.connect() as connection:
            row, acquired = await _claim_run(connection, key, slot)
        if row is None:
            if slot.phase == "due":
                return WeeklyReportRelease(
                    slot=slot, status="failed", issue="local_storage"
                )
            return WeeklyReportRelease(
                slot=slot,
                status=slot.phase,
                latest_ready_report_id=await reports.latest_ready_id(
                    scope_key, week_start
                ),
            )
        if row["status"] != "running":
            return _release_from_row(
                slot, row, await reports.latest_ready_id(scope_key, week_start)
            )
        report_id = UUID(row["report_id"])
        attempt = row["attempts"]
        report = await reports.get(str(report_id))
        if report is not None:
            result = ODataWeekResult(report=report)
        elif not acquired:
            return _release_from_row(
                slot, row, await reports.latest_ready_id(scope_key, week_start)
            )
        else:

            async def owns_release(connection: Connection) -> bool:
                active = await _select_run(connection, key)
                return (
                    active is not None
                    and active["status"] == "running"
                    and active["attempts"] == attempt
                )

            result = await reports.collect(
                settings, week_start, report_id=report_id, save_guard=owns_release
            )
        status = _result_status(result)
        issue = result.issue
        if status == "partial":
            issue = "report_incomplete"
        elif status == "failed" and issue is None:
            issue = "collection_failed"
        updated_at = slot.checked_at.astimezone(UTC) + timedelta(
            seconds=monotonic() - started
        )
        async with reports.database.connect() as connection:
            await connection.execute(
                """UPDATE onec_odata_weekly_releases
                   SET status=?, updated_at=?, issue=?
                   WHERE owner_id=? AND scope_key=? AND week_start=?
                     AND status='running' AND attempts=?""",
                (status, updated_at.isoformat(), issue, *key, attempt),
            )
            row = await _select_run(connection, key)
            await connection.commit()
        if row is None:
            return WeeklyReportRelease(
                slot=slot, status="failed", issue="local_storage"
            )
        return _release_from_row(
            slot, row, await reports.latest_ready_id(scope_key, week_start)
        )
    except (OSError, sqlite3.Error, RuntimeError):
        return WeeklyReportRelease(slot=slot, status="failed", issue="local_storage")
