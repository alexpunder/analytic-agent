"""Объекты без активных соединений; их можно использовать в разных event loop."""

from dataclasses import dataclass

from src.core.config import AppSettings
from src.memory.store import MemoryStore
from src.reports.production_plan import ProductionPlanStore
from src.skills.catalog import SkillCatalog
from src.storage.sqlite import SQLiteDatabase
from src.tools.demand_forecast import register_demand_forecast_tool
from src.tools.production_plan import register_production_plan_tool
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
    owner = settings.owner_id
    tools = ToolRegistry()
    if settings.demand_forecast_path is not None:
        register_demand_forecast_tool(
            tools, settings.resolve_path(settings.demand_forecast_path)
        )
    if settings.production_planning_enabled:
        register_production_plan_tool(
            tools,
            ProductionPlanStore(
                SQLiteDatabase(settings.resolve_path(settings.production_plan_db_path)),
                owner,
            ),
        )
    return AgentRuntime(settings, memory, skills, tools)
