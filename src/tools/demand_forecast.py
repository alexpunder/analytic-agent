"""Инструмент чтения одного локально настроенного снимка прогноза."""

from pathlib import Path
from typing import Annotated

from pydantic import Field

from src.reports.demand_forecast import (
    ForecastToolResult,
    forecast_summary,
    read_forecast_snapshot,
)
from src.tools.registry import ToolRegistry


def register_demand_forecast_tool(registry: ToolRegistry, path: Path) -> None:
    def get_demand_forecast(
        sku: Annotated[str, Field(min_length=1, max_length=100)] | None = None,
    ) -> ForecastToolResult:
        """Прочитать готовый прогноз продаж, его горизонт и ограничения.

        Args:
            sku: Точный идентификатор SKU из сохранённой истории, если он задан.
        """
        try:
            snapshot = read_forecast_snapshot(path)
        except ValueError as exc:
            return ForecastToolResult(text=str(exc), fact_count=0)
        return forecast_summary(snapshot, sku)

    registry.register(get_demand_forecast)
