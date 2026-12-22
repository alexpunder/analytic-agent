"""Объекты без активных соединений; их можно использовать в разных event loop."""

from dataclasses import dataclass

from src.core.config import AppSettings
from src.integrations.onec.channels import ChannelService
from src.integrations.onec.config import OneCSettings
from src.integrations.onec.odata import ODataSettings
from src.integrations.onec.retail import RetailService
from src.integrations.wildberries.config import WBSettings
from src.integrations.wildberries.service import WBService
from src.integrations.wildberries.summary import WBWeeklySummaryService
from src.memory.store import MemoryStore
from src.reports.owners.service import OwnerReportService
from src.reports.production_plan import ProductionPlanStore
from src.skills.catalog import SkillCatalog
from src.storage.sqlite import SQLiteDatabase
from src.tools.builtin import build_tools
from src.tools.demand_forecast import register_demand_forecast_tool
from src.tools.owners import register_owner_tools
from src.tools.production_plan import register_production_plan_tool
from src.tools.registry import ToolRegistry


@dataclass(frozen=True)
class AgentRuntime:
    settings: AppSettings
    memory: MemoryStore
    skills: SkillCatalog
    tools: ToolRegistry
    owner_reports: OwnerReportService | None = None


def create_runtime(
    settings: AppSettings | None = None, *, odata: ODataSettings | None = None
) -> AgentRuntime:
    settings = settings or AppSettings()
    memory = MemoryStore(
        SQLiteDatabase(settings.resolve_path(settings.memory_db_path)),
        settings.owner_id,
    )
    skills = SkillCatalog(settings.resolve_path(settings.skills_dir))
    wb, onec = WBSettings(), OneCSettings()
    owner = settings.owner_id
    tools = build_tools(
        memory, skills, wb, owner, onec, odata if odata is not None else ODataSettings()
    )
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
    reports = None
    if settings.owner_reports_enabled and wb.mode == onec.mode == "mock":
        reports = OwnerReportService(
            settings.resolve_path(settings.owner_reports_db_path),
            wb=WBWeeklySummaryService(WBService(wb, owner)),
            retail=RetailService(onec, owner),
            channels=ChannelService(onec, owner),
        )
        register_owner_tools(tools, reports, allow_create=wb.enabled and onec.enabled)
    return AgentRuntime(settings, memory, skills, tools, reports)
