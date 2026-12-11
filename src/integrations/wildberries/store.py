"""Страницы источника и результаты запусков WB в отдельной локальной SQLite."""

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite


class WBStore:
    def __init__(self, path: Path, owner_id: str, account_id: str):
        self.path, self.owner_id, self.account_id = path, owner_id, account_id

    async def _connect(self) -> aiosqlite.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = await aiosqlite.connect(self.path, timeout=5)
        try:
            await connection.execute("PRAGMA busy_timeout=5000")
            await connection.execute("PRAGMA journal_mode=WAL")
            await connection.executescript("""
                CREATE TABLE IF NOT EXISTS wb_runs (
                    id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
                    account_id TEXT NOT NULL, mode TEXT NOT NULL,
                    parameters TEXT NOT NULL, created_at TEXT NOT NULL,
                    status TEXT NOT NULL, result TEXT
                );
                CREATE TABLE IF NOT EXISTS wb_pages (
                    run_id TEXT NOT NULL, page INTEGER NOT NULL,
                    body TEXT NOT NULL, received_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, page)
                );
            """)
            return connection
        except BaseException:
            await connection.close()
            raise

    async def start(self, run_id: str, mode: str, parameters: dict) -> None:
        connection = await self._connect()
        try:
            await connection.execute(
                "INSERT INTO wb_runs VALUES (?, ?, ?, ?, ?, ?, 'running', NULL)",
                (
                    run_id,
                    self.owner_id,
                    self.account_id,
                    mode,
                    json.dumps(parameters, ensure_ascii=False),
                    datetime.now(UTC).isoformat(),
                ),
            )
            await connection.commit()
        finally:
            await connection.close()

    async def page(self, run_id: str, number: int, body: str) -> None:
        connection = await self._connect()
        try:
            await connection.execute(
                "INSERT INTO wb_pages VALUES (?, ?, ?, ?)",
                (run_id, number, body, datetime.now(UTC).isoformat()),
            )
            await connection.commit()
        finally:
            await connection.close()

    async def finish(self, run_id: str, status: str, result: str) -> None:
        connection = await self._connect()
        try:
            await connection.execute(
                "UPDATE wb_runs SET status=?, result=? WHERE id=? AND owner_id=? AND account_id=?",
                (status, result, run_id, self.owner_id, self.account_id),
            )
            await connection.commit()
        finally:
            await connection.close()

    async def get(self, run_id: str) -> dict[str, Any] | None:
        connection = await self._connect()
        try:
            async with connection.execute(
                "SELECT parameters, created_at, status, result, mode FROM wb_runs WHERE id=? AND owner_id=? AND account_id=?",
                (run_id, self.owner_id, self.account_id),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                return None
            return {
                "parameters": json.loads(row[0]),
                "created_at": row[1],
                "status": row[2],
                "result": json.loads(row[3]) if row[3] else None,
                "mode": row[4],
                "note": "running после перезапуска может означать прерванный запуск",
            }
        finally:
            await connection.close()

    async def iter_pages(self, run_id: str) -> AsyncIterator[tuple[int, str]]:
        """Порционно прочитать страницы своего запуска без сети и загрузки всей истории.

        Args:
            run_id: ID сохранённого запуска в текущих owner_id/account_id.

        Yields:
            Пары (номер страницы, исходный JSON) по возрастанию номера.
            Для чужого/несуществующего запуска страниц нет. Соединение чтения
            закрывается при окончании или закрытии итератора; не вызывать сеть
            во время обхода. Полноту и последовательность проверяет потребитель.
        """
        connection = await self._connect()
        try:
            async with connection.execute(
                "SELECT p.page, p.body FROM wb_pages p JOIN wb_runs r ON r.id=p.run_id "
                "WHERE r.id=? AND r.owner_id=? AND r.account_id=? ORDER BY p.page",
                (run_id, self.owner_id, self.account_id),
            ) as cursor:
                async for number, body in cursor:
                    yield number, body
        finally:
            await connection.close()
