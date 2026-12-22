"""Инструмент читает локально сохранённую версию плана."""

import re
from datetime import date
from typing import Annotated

from pydantic import Field

from src.reports.demand_forecast import ForecastToolResult
from src.reports.production_plan import (
    ProductionPlanStore,
    summarize_line,
    summarize_plan,
    summarize_validation,
)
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

    async def get_production_plan_line(
        plan_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")],
        sku: Annotated[str, Field(min_length=1, max_length=100)],
        week: date,
    ) -> ForecastToolResult:
        """Разложить точную строку плана по SKU и понедельнику: запас, срок, приходы и нормы."""
        saved = await store.get(plan_id)
        if saved is None:
            return ForecastToolResult(
                text="Сохранённая версия недоступна.", fact_count=0
            )
        return summarize_line(saved, sku, week)

    async def get_production_plan_validation(
        plan_id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")],
    ) -> ForecastToolResult:
        """Показать сверку производства, историю прогноза и ограничения плана по ID."""
        saved = await store.get(plan_id)
        if saved is None:
            return ForecastToolResult(
                text="Сохранённая версия недоступна.", fact_count=0
            )
        return summarize_validation(saved)

    registry.register(get_production_plan_line)
    registry.register(get_production_plan_validation)


async def verified_plan_reply(registry, prompt, previous_plan_id):
    """Разрешить только область ответа и идентификаторы, без генерации вывода моделью."""
    tools = {item.name: item.function for item in registry.definitions}
    plan_ids = {
        match.lower() for match in re.findall(r"\b[0-9a-f]{64}\b", prompt, re.I)
    }
    uuid = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
    keys = {key.lower() for key in re.findall(rf"\b{uuid}:{uuid}\b", prompt, re.I)}
    weeks = set(re.findall(r"\b\d{4}-\d{2}-\d{2}\b", prompt))
    if any(len(values) > 1 for values in (plan_ids, keys, weeks)):
        return ForecastToolResult(
            text="Для однозначного ответа укажите одну версию, один SKU и одну неделю.",
            fact_count=0,
            plan_id=previous_plan_id,
        )
    id_ = next(iter(plan_ids), previous_plan_id)
    key = next(iter(keys), None)
    week = next(iter(weeks), None)
    if week and not (key and id_):
        return ForecastToolResult(
            text="Для ответа за конкретную неделю укажите ID плана и полный SKU.",
            fact_count=0,
            plan_id=id_,
        )
    if key and week:
        try:
            day = date.fromisoformat(week)
        except ValueError:
            return ForecastToolResult(
                text="Укажите дату недели в формате YYYY-MM-DD.",
                fact_count=0,
                plan_id=id_,
            )
        return await tools["get_production_plan_line"](plan_id=id_, sku=key, week=day)
    if re.search(
        r"почему|объясн|строк|обосн|почему\s+столько", prompt, re.I
    ) and not re.search(r"p95|провер|над[её]ж|уверен|интервал|довер", prompt, re.I):
        return ForecastToolResult(
            text="Для однозначного обоснования укажите ID плана, полный SKU и дату понедельника (YYYY-MM-DD).",
            fact_count=0,
            plan_id=id_,
        )
    if re.search(r"p95|провер|над[её]ж|уверен|интервал|довер", prompt, re.I):
        overview = await tools["get_production_plan"](plan_id=id_) if not id_ else None
        pinned = id_ or overview.plan_id
        if pinned:
            return await tools["get_production_plan_validation"](plan_id=pinned)
        return overview
    return await tools["get_production_plan"](plan_id=id_, sku=key)
