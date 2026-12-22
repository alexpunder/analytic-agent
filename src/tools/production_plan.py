"""Инструмент читает локально сохранённую версию плана."""

from typing import Annotated

from pydantic import Field

from src.reports.demand_forecast import ForecastToolResult
from src.reports.production_plan import ProductionPlanStore, summarize_plan
from src.tools.registry import ToolRegistry


def register_production_plan_tool(
    registry: ToolRegistry, store: ProductionPlanStore
) -> None:
    async def get_production_plan(
        plan_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None,
        sku: Annotated[str, Field(min_length=1, max_length=100)] | None = None,
    ) -> ForecastToolResult:
        """Показать сохранённый план выпуска, сырья и закупок по ID или последний план."""
        if plan_id:
            saved = await store.get(plan_id)
        else:
            recent = await store.recent()
            saved = recent[0] if recent else None
        if saved is None:
            return ForecastToolResult(text="Сохранённый план недоступен.", fact_count=0)
        return summarize_plan(saved, sku)

    registry.register(get_production_plan)
