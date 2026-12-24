"""SQLite-снимки и контрольные точки сборки отчёта руководителя."""

import asyncio
import json
import sqlite3
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Literal
from uuid import uuid4

import aiosqlite
from pydantic import AwareDatetime

from src.reports.owners.archive_view import active_report_view
from src.reports.owners.inputs import DemoInputs
from src.reports.owners.models import OwnerReport, ReportContext, ReportRunRef
from src.reports.owners.scenarios import OwnerReportInvocation

INVOCATIONS = """
CREATE TABLE IF NOT EXISTS owners_report_invocations (
    run_id TEXT NOT NULL REFERENCES owners_report_runs(id),
    invocation TEXT NOT NULL,
    requested_at TEXT NOT NULL,
    PRIMARY KEY (run_id, invocation)
)
"""
MAIL_DELIVERIES = """
CREATE TABLE IF NOT EXISTS owners_report_mail (
    run_id TEXT PRIMARY KEY REFERENCES owners_report_runs(id),
    message BLOB NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('sending', 'sent', 'retry', 'rejected', 'uncertain')),
    updated_at TEXT NOT NULL
)
"""
MailStatus = Literal["sending", "sent", "retry", "rejected", "uncertain"]
MailOutcome = Literal["sent", "retry", "rejected", "uncertain"]
DELAY_MAIL = """
CREATE TABLE IF NOT EXISTS owners_report_delay_mail (
    scope TEXT NOT NULL,
    week_start TEXT NOT NULL,
    message BLOB NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('sending', 'sent', 'retry', 'rejected', 'uncertain')),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (scope, week_start)
)
"""
SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS owners_report_runs (
    id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    context TEXT NOT NULL,
    parent_id TEXT REFERENCES owners_report_runs(id),
    revision INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('running', 'ready', 'failed')),
    attempt INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    started_at TEXT NOT NULL,
    deadline TEXT NOT NULL,
    inputs_at TEXT,
    finished_at TEXT,
    error TEXT,
    inputs TEXT,
    report TEXT,
    data_status TEXT NOT NULL DEFAULT 'unavailable'
);
CREATE UNIQUE INDEX IF NOT EXISTS owners_report_request
    ON owners_report_runs(scope, context, COALESCE(parent_id, ''));
CREATE UNIQUE INDEX IF NOT EXISTS owners_report_active
    ON owners_report_runs(status) WHERE status = 'running';
CREATE TABLE IF NOT EXISTS owners_report_sections (
    run_id TEXT NOT NULL REFERENCES owners_report_runs(id),
    position INTEGER NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (run_id, position)
);
COMMIT;
"""
RUN_FIELDS = """
id, context, parent_id, revision, status, attempt, created_at, started_at,
deadline, inputs_at, finished_at, error, data_status
"""
HAS_SCHEMA = """
SELECT 1 FROM sqlite_schema WHERE type='table' AND name='owners_report_runs'
"""


class OwnerReportBusy(ValueError):
    """В базе уже выполняется сборка другого отчёта."""


class OwnerReportRun(ReportRunRef):
    """Состояние и контрольные времена запуска без выгрузок источников."""

    parent_id: str | None
    attempt: int
    created_at: AwareDatetime
    started_at: AwareDatetime
    deadline: AwareDatetime
    inputs_at: AwareDatetime | None
    finished_at: AwareDatetime | None
    error: str | None


@dataclass(frozen=True)
class RunClaim:
    run: OwnerReportRun
    acquired: bool


async def _one(db, query, values):
    async with db.execute(query, values) as cursor:
        return await cursor.fetchone()


async def _enable_wal(db):
    # При первом открытии PRAGMA может вернуть SQLITE_BUSY раньше busy_timeout.
    deadline = monotonic() + 5
    while True:
        try:
            await _one(db, "PRAGMA journal_mode=WAL", ())
            return
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or monotonic() >= deadline:
                raise
            await asyncio.sleep(0.05)


def _run(row, context: ReportContext | None = None) -> OwnerReportRun:
    if context is None:
        context = ReportContext.model_validate_json(row["context"])
    fields = dict(row)
    if row["status"] == "running" and row["deadline"] <= datetime.now(UTC).isoformat():
        fields.update(status="failed", error="interrupted", finished_at=row["deadline"])
    return OwnerReportRun(
        **{key: fields[key] for key in OwnerReportRun.model_fields if key in fields},
        mode=context.mode,
        period=context.periods.current,
    )


class OwnerReportStore:
    """Хранилище в границах владельца, двух источников и режима."""

    def __init__(
        self,
        path: Path,
        *,
        owner_id: str,
        wb_account: str,
        onec_database: str,
        mode: str,
    ):
        self.path = path
        self.scope = json.dumps((owner_id, wb_account, onec_database, mode))

    @asynccontextmanager
    async def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.path, timeout=5) as db:
            db.row_factory = aiosqlite.Row
            await _enable_wal(db)
            await db.execute("PRAGMA foreign_keys=ON")
            if not await _one(db, HAS_SCHEMA, ()):
                await db.executescript(SCHEMA)
            yield db

    @asynccontextmanager
    async def _read(self):
        if not self.path.is_file():
            yield None
            return
        uri = self.path.resolve().as_uri() + "?mode=ro"
        async with aiosqlite.connect(uri, uri=True, timeout=5) as db:
            db.row_factory = aiosqlite.Row
            exists = await _one(db, HAS_SCHEMA, ())
            yield db if exists else None

    async def _save_products(self, db, report_id, rows):
        from pydantic import TypeAdapter

        from src.integrations.onec.odata_products import CostSale

        await db.execute(
            "CREATE TABLE IF NOT EXISTS owner_product_rows(scope TEXT,report_id TEXT,payload BLOB,PRIMARY KEY(scope,report_id))"
        )
        await db.execute(
            "INSERT OR REPLACE INTO owner_product_rows VALUES(?,?,?)",
            (
                self.scope,
                report_id,
                TypeAdapter(tuple[CostSale, ...]).dump_json(rows),
            ),
        )

    async def products(self, report_id):
        from pydantic import TypeAdapter

        from src.integrations.onec.odata_products import CostSale

        async with self._connect() as db:
            if not await _one(
                db, "SELECT 1 FROM sqlite_master WHERE name='owner_product_rows'", ()
            ):
                return ()
            row = await _one(
                db,
                "SELECT payload FROM owner_product_rows WHERE scope=? AND report_id=?",
                (self.scope, report_id),
            )
        return (
            TypeAdapter(tuple[CostSale, ...]).validate_json(row["payload"])
            if row
            else ()
        )

    async def claim(
        self,
        context: ReportContext,
        *,
        parent: OwnerReport | None,
        invocation: OwnerReportInvocation | None = None,
    ) -> RunClaim:
        """Атомарно получить право на сборку или вернуть существующий запуск."""
        recipe = context.model_dump_json()
        parent_id = parent.id if parent else None
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            now = datetime.now(UTC)
            started = now.isoformat()
            deadline = (now + timedelta(seconds=context.timeout_seconds)).isoformat()
            await db.execute(
                """UPDATE owners_report_runs SET status='failed',
                       error='interrupted', finished_at=deadline
                   WHERE status='running' AND deadline<=?""",
                (started,),
            )
            row = await _one(
                db,
                f"""SELECT {RUN_FIELDS} FROM owners_report_runs
                   WHERE scope=? AND context=? AND parent_id IS ?""",
                (self.scope, recipe, parent_id),
            )
            if row and row["status"] in ("ready", "running"):
                if invocation is not None:
                    await self._record_invocation(db, row["id"], invocation, started)
                await db.commit()
                return RunClaim(_run(row, context), False)
            if await _one(
                db, "SELECT 1 FROM owners_report_runs WHERE status='running'", ()
            ):
                raise OwnerReportBusy("В этой базе уже выполняется сборка отчёта")
            run_id = row["id"] if row else str(uuid4())
            if row:
                await db.execute(
                    """UPDATE owners_report_runs SET status='running', attempt=attempt+1,
                       started_at=?, deadline=?, finished_at=NULL, error=NULL
                       WHERE scope=? AND id=?""",
                    (started, deadline, self.scope, run_id),
                )
            else:
                await db.execute(
                    """INSERT INTO owners_report_runs
                       (id, scope, context, parent_id, revision, status, attempt,
                        created_at, started_at, deadline)
                       VALUES (?, ?, ?, ?, ?, 'running', 1, ?, ?, ?)""",
                    (
                        run_id,
                        self.scope,
                        recipe,
                        parent_id,
                        parent.revision + 1 if parent else 1,
                        started,
                        started,
                        deadline,
                    ),
                )
            if invocation is not None:
                await self._record_invocation(db, run_id, invocation, started)
            run = _run(await self._row(db, run_id), context)
            await db.commit()
            return RunClaim(run, True)

    async def _record_invocation(self, db, run_id, invocation, now):
        # Отдельная таблица позволяет открывать базы, созданные ещё в OR-004.
        await db.execute(INVOCATIONS)
        await db.execute(
            """INSERT INTO owners_report_invocations VALUES (?, ?, ?)
               ON CONFLICT(run_id, invocation) DO NOTHING""",
            (run_id, invocation.model_dump_json(), now),
        )

    async def _row(self, db, run_id):
        return await _one(
            db,
            f"SELECT {RUN_FIELDS} FROM owners_report_runs WHERE scope=? AND id=?",
            (self.scope, run_id),
        )

    async def claim_mail(
        self,
        run_id: str,
        message: bytes | None = None,
        *,
        check_existing: Callable[[bytes, MailStatus], None] | None = None,
        retry_rejected: bool = False,
    ) -> tuple[MailStatus, bytes | None] | None:
        """Зарезервировать доставку своего готового снимка и вернуть сохранённое MIME.

        None означает, что для первой попытки требуется подготовить письмо.
        При активной или завершённой доставке возвращается только статус.
        check_existing может отклонить попытку с изменёнными реквизитами.
        """
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            run = await self._row(db, run_id)
            if run is None or run["status"] != "ready":
                raise ValueError("Готовый снимок недоступен")
            await db.execute(MAIL_DELIVERIES)
            row = await _one(
                db,
                "SELECT status, message FROM owners_report_mail WHERE run_id=?",
                (run_id,),
            )
            now = datetime.now(UTC).isoformat()
            if row:
                status = row["status"]
                if check_existing is not None:
                    check_existing(row["message"], status)
                if status == "retry":
                    message = row["message"]
                elif not (retry_rejected and status == "rejected"):
                    return status, None
                if message is None:
                    return None
                await db.execute(
                    """UPDATE owners_report_mail SET message=?, status='sending', updated_at=?
                       WHERE run_id=?""",
                    (message, now, run_id),
                )
            elif message is None:
                return None
            else:
                await db.execute(
                    "INSERT INTO owners_report_mail VALUES (?, ?, 'sending', ?)",
                    (run_id, message, now),
                )
            await db.commit()
        return "sending", message

    async def finish_mail(self, run_id: str, status: MailOutcome) -> None:
        """Записать результат своей зарезервированной попытки доставки."""
        async with self._connect() as db:
            await db.execute(
                """UPDATE owners_report_mail SET status=?, updated_at=?
                   WHERE run_id=? AND status='sending'
                   AND EXISTS (SELECT 1 FROM owners_report_runs WHERE id=? AND scope=?)""",
                (status, datetime.now(UTC).isoformat(), run_id, run_id, self.scope),
            )
            await db.commit()

    async def claim_delay_mail(
        self, week_start: date, message: bytes | None
    ) -> tuple[MailStatus, bytes | None] | None:
        """Получить право на первое письмо о задержке или повтор сохранённого."""
        key = (self.scope, week_start.isoformat())
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute(DELAY_MAIL)
            row = await _one(
                db,
                "SELECT status, message FROM owners_report_delay_mail WHERE scope=? AND week_start=?",
                key,
            )
            now = datetime.now(UTC).isoformat()
            if row is not None:
                if row["status"] != "retry":
                    return row["status"], None
                message = row["message"]
                await db.execute(
                    """UPDATE owners_report_delay_mail SET status='sending', updated_at=?
                       WHERE scope=? AND week_start=?""",
                    (now, *key),
                )
            elif message is None:
                return None
            else:
                await db.execute(
                    "INSERT INTO owners_report_delay_mail VALUES (?, ?, ?, 'sending', ?)",
                    (*key, message, now),
                )
            await db.commit()
        return "sending", message

    async def finish_delay_mail(self, week_start: date, status: MailOutcome) -> None:
        """Записать результат зарезервированной отправки о задержке недели."""
        async with self._connect() as db:
            await db.execute(
                """UPDATE owners_report_delay_mail SET status=?, updated_at=?
                   WHERE scope=? AND week_start=? AND status='sending'""",
                (
                    status,
                    datetime.now(UTC).isoformat(),
                    self.scope,
                    week_start.isoformat(),
                ),
            )
            await db.commit()

    async def latest_ready(self, context: ReportContext) -> OwnerReportRun | None:
        """Найти последнюю готовую ревизию точного рецепта без ограничения списка."""
        async with self._read() as db:
            if db is None:
                return None
            row = await _one(
                db,
                f"""SELECT {RUN_FIELDS} FROM owners_report_runs
                WHERE scope=? AND context=? AND status='ready'
                ORDER BY revision DESC, finished_at DESC LIMIT 1""",
                (self.scope, context.model_dump_json()),
            )
        return _run(row, context) if row else None

    async def remember_sellers(self, fingerprint: str, sellers: dict[str, str]) -> None:
        """Запомнить последнюю подтверждённую привязку РАСК отдельно от снимков."""
        async with self._connect() as db:
            await db.execute("""CREATE TABLE IF NOT EXISTS owners_rask_scope(
                scope TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, sellers TEXT NOT NULL)""")
            await db.execute(
                """INSERT OR REPLACE INTO owners_rask_scope
                (scope,fingerprint,sellers) VALUES(?,?,?)""",
                (self.scope, fingerprint, json.dumps(sellers)),
            )
            await db.commit()

    async def known_sellers(self, fingerprint: str) -> dict[str, str] | None:
        """До первого подтверждения ключа нельзя автоматически выбирать кабинет."""
        async with self._read() as db:
            if db is None or not await _one(
                db,
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='owners_rask_scope'",
                (),
            ):
                return None
            row = await _one(
                db,
                "SELECT sellers FROM owners_rask_scope WHERE scope=? AND fingerprint=?",
                (self.scope, fingerprint),
            )
        return json.loads(row["sellers"]) if row else None

    async def primary_run(self, context: ReportContext) -> OwnerReportRun | None:
        """Найти первоначальную ревизию точного запроса без запуска сборки."""
        async with self._read() as db:
            if db is None:
                return None
            row = await _one(
                db,
                f"""SELECT {RUN_FIELDS} FROM owners_report_runs
                    WHERE scope=? AND context=? AND parent_id IS NULL""",
                (self.scope, context.model_dump_json()),
            )
        return _run(row, context) if row else None

    async def latest_full_demo_run(self, week_start: date) -> OwnerReportRun | None:
        """Найти последнюю готовую сборку full_demo с допустимой датой."""
        async with self._read() as db:
            if db is None:
                return None
            row = await _one(
                db,
                f"""SELECT {RUN_FIELDS} FROM owners_report_runs
                    WHERE scope=? AND status='ready' AND data_status!='unavailable'
                      AND json_extract(context, '$.request.demo_scenario')='full_demo'
                      AND json_extract(context, '$.periods.current.start')<=?
                    ORDER BY json_extract(context, '$.periods.current.start') DESC,
                             finished_at DESC, revision DESC, id DESC
                    LIMIT 1""",
                (self.scope, week_start.isoformat()),
            )
        return _run(row) if row else None

    async def status(self, run_id: str) -> OwnerReportRun | None:
        """Прочитать состояние своего запуска; истёкший running виден как прерванный."""
        async with self._read() as db:
            row = await self._row(db, run_id) if db else None
        return _run(row) if row else None

    async def recent_ready(self) -> tuple[OwnerReportRun, ...]:
        """Перечислить до 30 последних готовых снимков текущего владельца."""
        async with self._read() as db:
            if db is None:
                return ()
            async with db.execute(
                f"""SELECT {RUN_FIELDS} FROM owners_report_runs
                    WHERE scope=? AND status='ready'
                    ORDER BY finished_at DESC, revision DESC, id DESC LIMIT 30""",
                (self.scope,),
            ) as cursor:
                return tuple(_run(row) for row in await cursor.fetchall())

    async def get_inputs(self, run_id: str) -> DemoInputs | None:
        """Прочитать зафиксированный bundle, включая stub и native mock-артефакты."""
        async with self._read() as db:
            if db is None:
                return None
            row = await _one(
                db,
                "SELECT inputs FROM owners_report_runs WHERE scope=? AND id=?",
                (self.scope, run_id),
            )
        return (
            DemoInputs.model_validate_json(row["inputs"])
            if row and row["inputs"]
            else None
        )

    async def _write(self, db, run, assignments, values, conditions=""):
        # Номер попытки не даёт просроченному исполнителю записать данные за новую.
        cursor = await db.execute(
            f"""UPDATE owners_report_runs SET {assignments}
                WHERE scope=? AND id=? AND status='running' AND attempt=?
                {conditions}""",
            (*values, self.scope, run.id, run.attempt),
        )
        return cursor.rowcount == 1

    async def save_inputs(self, run: OwnerReportRun, inputs: DemoInputs) -> None:
        """Однократно записать полный bundle до начала сборки разделов."""
        now = datetime.now(UTC).isoformat()
        async with self._connect() as db:
            if not await self._write(
                db,
                run,
                "inputs=?, inputs_at=?",
                (inputs.model_dump_json(), now),
                "AND inputs IS NULL AND julianday(deadline)>julianday('now')",
            ):
                raise RuntimeError("Контрольная точка недоступна")
            await db.commit()

    async def finish(
        self, run: OwnerReportRun, report: OwnerReport, *, products=None
    ) -> None:
        """Атомарно опубликовать семь разделов и сведения об источниках снимка."""
        if (report.id, report.revision, report.parent_id, report.status) != (
            run.id,
            run.revision,
            run.parent_id,
            "ready",
        ):
            raise ValueError("Отчёт не соответствует запуску")
        header = report.model_dump_json(exclude={"sections", "context"})
        sections = [
            (run.id, i, s.model_dump_json()) for i, s in enumerate(report.sections)
        ]
        now = datetime.now(UTC).isoformat()
        async with self._connect() as db:
            if not await self._write(
                db,
                run,
                "status='ready', report=?, data_status=?, finished_at=?",
                (header, report.data_status, now),
                """AND (inputs IS NOT NULL OR json_extract(context, '$.mode')='hybrid')
                   AND julianday(deadline)>julianday('now')""",
            ):
                raise RuntimeError("Запуск недоступен для завершения")
            if products is not None:
                await self._save_products(db, run.id, products)
            await db.executemany(
                "INSERT INTO owners_report_sections VALUES (?, ?, ?)", sections
            )
            await db.commit()

    async def fail(self, run: OwnerReportRun, reason: str) -> None:
        """Зафиксировать безопасный код сбоя без текста внешнего исключения."""
        async with self._connect() as db:
            await self._write(
                db,
                run,
                "status='failed', error=?, finished_at=?",
                (reason, datetime.now(UTC).isoformat()),
            )
            await db.commit()

    async def get(self, run_id: str) -> OwnerReport | None:
        """Открыть готовую версию с разделами без доступа к входам или пересчёта."""
        async with self._read() as db:
            if db is None:
                return None
            async with db.execute(
                """SELECT r.report, r.context, s.payload FROM owners_report_runs r
                   JOIN owners_report_sections s ON s.run_id=r.id
                   WHERE r.scope=? AND r.id=? AND r.status='ready' ORDER BY s.position""",
                (self.scope, run_id),
            ) as cursor:
                rows = await cursor.fetchall()
        if not rows:
            return None
        report = json.loads(rows[0]["report"])
        report["context"] = json.loads(rows[0]["context"])
        report["sections"] = [json.loads(row["payload"]) for row in rows]
        return active_report_view(OwnerReport.model_validate(report))
