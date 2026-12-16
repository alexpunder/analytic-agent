"""Объекты без активных соединений; их можно использовать в разных event loop."""

from dataclasses import dataclass

from src.core.config import AppSettings
from src.integrations.onec.config import OneCSettings
from src.integrations.wildberries.config import WBSettings
from src.memory.store import MemoryStore
from src.skills.catalog import SkillCatalog
from src.storage.sqlite import SQLiteDatabase
from src.tools.builtin import build_tools
from src.tools.registry import ToolRegistry


@dataclass(frozen=True)
class AgentRuntime:
    settings: AppSettings
    memory: MemoryStore
    skills: SkillCatalog
    tools: ToolRegistry


def create_runtime(settings: AppSettings | None = None) -> AgentRuntime:
    settings = settings or AppSettings()
    memory = MemoryStore(
        SQLiteDatabase(settings.resolve_path(settings.memory_db_path)),
        settings.owner_id,
    )
    skills = SkillCatalog(settings.resolve_path(settings.skills_dir))
    return AgentRuntime(
        settings,
        memory,
        skills,
        build_tools(memory, skills, WBSettings(), settings.owner_id, OneCSettings()),
    )
