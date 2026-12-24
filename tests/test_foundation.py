"""Память, инструменты и навыки проверяются без реальных бизнес-источников."""

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from src.core.config import PROJECT_ROOT
from src.memory.context import recent_turns
from src.memory.models import Conversation, MemoryFact
from src.memory.store import MemoryStore
from src.skills.catalog import SkillCatalog
from src.storage.sqlite import SQLiteDatabase
from src.tools.registry import ToolRegistry


class MemoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = SQLiteDatabase(Path(directory.name) / "memory.sqlite3")
        self.memory = MemoryStore(self.database, "owner-a")

    async def test_round_trip_preserves_tool_calls_and_owner_isolation(self):
        history = [
            ModelRequest(parts=[UserPromptPart("Предпочтения?")]),
            ModelResponse(parts=[ToolCallPart("search_memory", {}, tool_call_id="a")]),
            ModelRequest(parts=[ToolReturnPart("search_memory", [], tool_call_id="a")]),
            ModelResponse(parts=[TextPart("Пока нет")]),
        ]
        conversation = Conversation(
            id="chat",
            title="Вопрос",
            messages=[{"role": "user", "content": "Вопрос"}],
            history=history,
        )
        await self.memory.save_conversation(conversation)
        restored = await MemoryStore(self.database, "owner-a").load_conversation("chat")
        self.assertEqual(restored.history, history)
        self.assertEqual(restored.messages, conversation.messages)
        other = MemoryStore(self.database, "owner-b")
        self.assertIsNone(await other.load_conversation("chat"))
        self.assertEqual(await other.list_conversations(), [])

    async def test_fact_update_unicode_search_and_delete(self):
        await self.memory.save_fact(
            MemoryFact(key="Валюта", value="Рубли", source="user:test")
        )
        before = (await self.memory.search_facts("ВАЛЮТА"))[0]
        await self.memory.save_fact(
            MemoryFact(key="Валюта", value="Рубли, без копеек", source="user:edit")
        )
        facts = await self.memory.search_facts("валюта РУБЛИ")
        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0].created_at, before.created_at)
        self.assertEqual(facts[0].source, "user:edit")
        self.assertEqual(await MemoryStore(self.database, "owner-b").search_facts(), [])
        await self.memory.delete_fact("preferences", "Валюта")
        self.assertEqual(await self.memory.search_facts(), [])

    async def test_parallel_initial_writes_and_parameterized_keys(self):
        await asyncio.gather(
            *(
                self.memory.save_fact(
                    MemoryFact(key=f"fact-{index}", value="x", source="user:test")
                )
                for index in range(3)
            )
        )
        await self.memory.save_fact(
            MemoryFact(
                key="'; DROP TABLE memory_facts; --", value="x", source="user:test"
            )
        )
        self.assertEqual(len(await self.memory.search_facts(limit=10)), 4)


class ContextAndSkillsTests(unittest.TestCase):
    def test_context_retains_complete_tool_turn_and_full_input(self):
        history = [
            ModelRequest(parts=[UserPromptPart("Старый вопрос")]),
            ModelResponse(parts=[TextPart("Старый ответ")]),
            ModelRequest(parts=[UserPromptPart("Новый вопрос")]),
            ModelResponse(parts=[ToolCallPart("search_memory", {}, "a")]),
            ModelRequest(parts=[ToolReturnPart("search_memory", [], "a")]),
            ModelResponse(parts=[TextPart("Новый ответ")]),
        ]
        self.assertEqual(recent_turns(history, 1), history[2:])
        self.assertEqual(len(history), 6)

    def test_catalog_rejects_arbitrary_paths(self):
        catalog = SkillCatalog(PROJECT_ROOT / "skills")
        self.assertTrue(catalog.read("analytical_answer").instructions)
        with self.assertRaises(ValueError):
            catalog.read("../../AGENTS.md")

    def test_registry_rejects_duplicate_and_mutating_tools(self):
        def example() -> str:
            """Example."""
            return "ok"

        registry = ToolRegistry()
        registry.register(example)
        with self.assertRaises(ValueError):
            registry.register(example)
        with self.assertRaises(ValueError):
            ToolRegistry().register(example, read_only=False)


if __name__ == "__main__":
    unittest.main()
