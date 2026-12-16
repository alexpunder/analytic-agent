"""Короткие транзакции SQLite, изоляция владельца/базы/режима и исходные страницы."""

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

from src.integrations.onec.models import OneCResult


class OneCStore:
    def __init__(self, path: Path, owner_id: str, database_id: str, mode: str):
        self.path, self.scope = path, (owner_id, database_id, mode)

    @asynccontextmanager
    async def connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.path, timeout=5) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            await db.execute("PRAGMA journal_mode=WAL")
            await db.execute("PRAGMA foreign_keys=ON")
            await db.executescript("""
                CREATE TABLE IF NOT EXISTS onec_runs (
                    id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, database_id TEXT NOT NULL,
                    mode TEXT NOT NULL, parameters TEXT NOT NULL, created_at TEXT NOT NULL,
                    status TEXT NOT NULL, result TEXT);
                CREATE TABLE IF NOT EXISTS onec_pages (
                    run_id TEXT NOT NULL REFERENCES onec_runs(id), page INTEGER NOT NULL,
                    body TEXT NOT NULL, received_at TEXT NOT NULL, PRIMARY KEY(run_id, page));
            """)
            await db.commit()
            yield db

    async def start(self, result: OneCResult, parameters: dict) -> None:
        """Сохранить running до сети; нет токенов, URL и произвольного текста запроса."""
        if (result.database_id, result.mode) != self.scope[1:]:
            raise ValueError("Область результата не совпадает с хранилищем")
        async with self.connect() as db:
            await db.execute(
                "INSERT INTO onec_runs VALUES (?, ?, ?, ?, ?, ?, 'running', NULL)",
                (
                    result.run_id,
                    *self.scope,
                    json.dumps(parameters, ensure_ascii=False),
                    result.retrieved_at.isoformat(),
                ),
            )
            await db.commit()

    async def page(self, run_id: str, number: int, body: str) -> None:
        """Идемпотентная запись своей страницы; другая область не может её изменить."""
        if type(number) is not int or number < 1:
            raise ValueError("Номер страницы должен быть положительным целым")
        async with self.connect() as db:
            cursor = await db.execute(
                """INSERT OR IGNORE INTO onec_pages
                SELECT id, ?, ?, ? FROM onec_runs WHERE id=? AND owner_id=? AND database_id=? AND mode=? AND status='running'""",
                (number, body, datetime.now(UTC).isoformat(), run_id, *self.scope),
            )
            if cursor.rowcount == 0:
                async with db.execute(
                    "SELECT p.body FROM onec_pages p JOIN onec_runs r ON r.id=p.run_id WHERE r.id=? AND r.owner_id=? AND r.database_id=? AND r.mode=? AND r.status='running' AND p.page=?",
                    (run_id, *self.scope, number),
                ) as rows:
                    row = await rows.fetchone()
                if row is None or row[0] != body:
                    raise ValueError(
                        "Страница недоступна или повтор имеет другое содержимое"
                    )
            await db.commit()

    async def finish(self, result: OneCResult) -> None:
        if (result.database_id, result.mode) != self.scope[1:]:
            raise ValueError("Область результата не совпадает с хранилищем")
        async with self.connect() as db:
            cursor = await db.execute(
                "UPDATE onec_runs SET status=?, result=? WHERE id=? AND owner_id=? AND database_id=? AND mode=? AND status='running'",
                (result.status, result.model_dump_json(), result.run_id, *self.scope),
            )
            if cursor.rowcount != 1:
                raise ValueError("Запуск недоступен либо уже завершён")
            await db.commit()

    async def get(self, run_id: str) -> dict | None:
        """Прочитать свой запуск без сети; running после перезапуска может быть прерван."""
        async with self.connect() as db:
            async with db.execute(
                "SELECT status, result, parameters FROM onec_runs WHERE id=? AND owner_id=? AND database_id=? AND mode=?",
                (run_id, *self.scope),
            ) as cursor:
                row = await cursor.fetchone()
        return (
            {
                "status": row[0],
                "result": OneCResult.model_validate_json(row[1]) if row[1] else None,
                "parameters": json.loads(row[2]),
            }
            if row
            else None
        )

    async def iter_pages(self, run_id: str):
        """Читать исходные страницы порциями без float; вызывающий код декодирует body."""
        async with self.connect() as db:
            async with db.execute(
                "SELECT p.body FROM onec_pages p JOIN onec_runs r ON r.id=p.run_id WHERE r.id=? AND r.owner_id=? AND r.database_id=? AND r.mode=? ORDER BY p.page",
                (run_id, *self.scope),
            ) as cursor:
                async for row in cursor:
                    yield row[0]
