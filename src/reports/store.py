"""Короткие транзакции хранения версий отчёта в существующей базе WB."""

from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from pathlib import Path

import aiosqlite

from src.reports.wb import WBReport


class WBReportStore:
    """Все чтения ограничены владельцем, кабинетом и режимом; async-клиентов нет."""

    def __init__(self, path: Path, owner_id: str, account_id: str, mode: str):
        self.path, self.scope = path, (owner_id, account_id, mode)

    @asynccontextmanager
    async def connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.path, timeout=5) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("PRAGMA busy_timeout=5000")
            await db.execute("PRAGMA journal_mode=WAL")
            await db.execute("""CREATE TABLE IF NOT EXISTS wb_reports (
                id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, account_id TEXT NOT NULL,
                mode TEXT NOT NULL, week_start TEXT NOT NULL, revision INTEGER NOT NULL,
                include_yoy INTEGER NOT NULL, parent_id TEXT, created_at TEXT NOT NULL,
                status TEXT NOT NULL, payload TEXT,
                UNIQUE(owner_id, account_id, mode, week_start, revision))""")
            await db.commit()
            yield db

    async def start(
        self, report_id: str, week: date, include_yoy: bool, parent_id: str | None
    ) -> int:
        """Атомарно выделить версию недели и сохранить running до получения данных."""
        async with self.connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "SELECT COALESCE(MAX(revision),0)+1 FROM wb_reports WHERE owner_id=? AND account_id=? AND mode=? AND week_start=?",
                (*self.scope, week.isoformat()),
            ) as cursor:
                revision = (await cursor.fetchone())[0]
            await db.execute(
                "INSERT INTO wb_reports VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', NULL)",
                (
                    report_id,
                    *self.scope,
                    week.isoformat(),
                    revision,
                    int(include_yoy),
                    parent_id,
                    datetime.now(UTC).isoformat(),
                ),
            )
            await db.commit()
            return revision

    async def finish(self, report: WBReport) -> None:
        """Зафиксировать снимок однократно; готовые версии не перезаписываются."""
        if (report.summary.account_id, report.summary.mode) != self.scope[1:]:
            raise ValueError("Кабинет/режим отчёта не совпадает с хранилищем")
        async with self.connect() as db:
            cursor = await db.execute(
                """UPDATE wb_reports SET status='ready', payload=?
                WHERE id=? AND owner_id=? AND account_id=? AND mode=? AND status='running'
                AND week_start=? AND revision=? AND include_yoy=? AND parent_id IS ?""",
                (
                    report.model_dump_json(),
                    report.report_id,
                    *self.scope,
                    report.summary.period.start.isoformat(),
                    report.revision,
                    int(report.include_yoy),
                    report.parent_id,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError("Запуск недоступен либо уже завершён")
            await db.commit()

    async def fail(self, report_id: str) -> None:
        """Сохранить общий статус failed без секретов и текста внешнего исключения."""
        async with self.connect() as db:
            await db.execute(
                "UPDATE wb_reports SET status='failed' WHERE id=? AND owner_id=? AND account_id=? AND mode=? AND status='running'",
                (report_id, *self.scope),
            )
            await db.commit()

    async def get(self, report_id: str) -> WBReport | None:
        """Прочитать готовый снимок без источников, пересчёта и модели; чужой ID → None."""
        async with self.connect() as db:
            async with db.execute(
                "SELECT payload FROM wb_reports WHERE id=? AND owner_id=? AND account_id=? AND mode=? AND status='ready'",
                (report_id, *self.scope),
            ) as cursor:
                row = await cursor.fetchone()
        return WBReport.model_validate_json(row[0]) if row else None

    async def recent(self) -> list[dict]:
        """Последние 50 запусков своей области, включая failed и незавершённые running."""
        async with self.connect() as db:
            async with db.execute(
                "SELECT id, week_start, revision, created_at, status FROM wb_reports WHERE owner_id=? AND account_id=? AND mode=? ORDER BY created_at DESC, revision DESC LIMIT 50",
                self.scope,
            ) as cursor:
                return [dict(row) for row in await cursor.fetchall()]
