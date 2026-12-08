"""SQLite-репозиторий диалогов и фактов с изоляцией по владельцу."""

import json
from datetime import UTC, datetime

from pydantic_ai.messages import ModelMessagesTypeAdapter

from src.memory.models import (
    Conversation,
    ConversationSummary,
    MemoryFact,
    StoredFact,
)
from src.storage.sqlite import SQLiteDatabase


class MemoryStore:
    def __init__(self, database: SQLiteDatabase, owner_id: str):
        self.database = database
        self.owner_id = owner_id

    async def save_conversation(self, conversation: Conversation) -> None:
        timestamp = datetime.now(UTC).isoformat()
        async with self.database.connect() as connection:
            await connection.execute(
                """INSERT INTO conversations
                   (owner_id, id, title, messages_json, history_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(owner_id, id) DO UPDATE SET
                     title=excluded.title, messages_json=excluded.messages_json,
                     history_json=excluded.history_json, updated_at=excluded.updated_at""",
                (
                    self.owner_id,
                    conversation.id,
                    conversation.title,
                    json.dumps(conversation.messages, ensure_ascii=False),
                    ModelMessagesTypeAdapter.dump_json(conversation.history).decode(),
                    timestamp,
                    timestamp,
                ),
            )
            await connection.commit()

    async def load_conversation(self, conversation_id: str) -> Conversation | None:
        async with self.database.connect() as connection:
            async with connection.execute(
                "SELECT * FROM conversations WHERE owner_id=? AND id=?",
                (self.owner_id, conversation_id),
            ) as cursor:
                row = await cursor.fetchone()
        if row is None:
            return None
        return Conversation(
            id=row["id"],
            title=row["title"],
            messages=json.loads(row["messages_json"]),
            history=ModelMessagesTypeAdapter.validate_json(row["history_json"]),
        )

    async def list_conversations(self, limit: int = 30) -> list[ConversationSummary]:
        if not 1 <= limit <= 100:
            raise ValueError("limit должен быть от 1 до 100")
        async with self.database.connect() as connection:
            async with connection.execute(
                """SELECT id, title, updated_at FROM conversations
                   WHERE owner_id=? ORDER BY updated_at DESC LIMIT ?""",
                (self.owner_id, limit),
            ) as cursor:
                rows = await cursor.fetchall()
        return [ConversationSummary(**dict(row)) for row in rows]

    async def delete_conversation(self, conversation_id: str) -> None:
        async with self.database.connect() as connection:
            await connection.execute(
                "DELETE FROM conversations WHERE owner_id=? AND id=?",
                (self.owner_id, conversation_id),
            )
            await connection.commit()

    async def save_fact(self, fact: MemoryFact) -> None:
        """Вызывать только из доверенного сценария явного сохранения пользователем."""
        timestamp = datetime.now(UTC).isoformat()
        async with self.database.connect() as connection:
            await connection.execute(
                """INSERT INTO memory_facts
                   (owner_id, namespace, key, value, source, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(owner_id, namespace, key) DO UPDATE SET
                     value=excluded.value, source=excluded.source,
                     updated_at=excluded.updated_at""",
                (
                    self.owner_id,
                    fact.namespace,
                    fact.key,
                    fact.value,
                    fact.source,
                    timestamp,
                    timestamp,
                ),
            )
            await connection.commit()

    async def search_facts(self, query: str = "", limit: int = 5) -> list[StoredFact]:
        if not 1 <= limit <= 50 or len(query) > 200:
            raise ValueError("Допустимы limit от 1 до 50 и запрос до 200 символов")
        # Поиск в Python обеспечивает регистронезависимое сравнение кириллицы:
        # SQLite LIKE без ICU не выполняет Unicode case folding.
        words = query.casefold().split()
        async with self.database.connect() as connection:
            async with connection.execute(
                "SELECT * FROM memory_facts WHERE owner_id=? ORDER BY updated_at DESC",
                (self.owner_id,),
            ) as cursor:
                facts = []
                async for row in cursor:
                    text = " ".join(
                        row[field] for field in ("namespace", "key", "value")
                    ).casefold()
                    if all(word in text for word in words):
                        facts.append(
                            StoredFact(
                                **{key: row[key] for key in StoredFact.model_fields}
                            )
                        )
                        if len(facts) == limit:
                            break
        return facts

    async def delete_fact(self, namespace: str, key: str) -> None:
        async with self.database.connect() as connection:
            await connection.execute(
                "DELETE FROM memory_facts WHERE owner_id=? AND namespace=? AND key=?",
                (self.owner_id, namespace, key),
            )
            await connection.commit()
