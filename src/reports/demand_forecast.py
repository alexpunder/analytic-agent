"""Локальное чтение снимка и подписи готовых показателей прогноза."""

import re
from collections.abc import Iterable
from decimal import Decimal
from html import escape
from pathlib import Path
from typing import Annotated

from pydantic import Field, TypeAdapter, ValidationError
from pydantic_ai.messages import ModelMessage, ToolReturnPart

from src.analytics.demand_forecast import DemandBacktest, DemandForecast
from src.analytics.wb_grounding import GroundedAnswer
from src.reports.owners.base import Contract

TOOL_NAME = "get_demand_forecast"
PLAN_TOOL_NAME = "get_production_plan"
PLAN_TOOL_NAMES = frozenset(
    {PLAN_TOOL_NAME, "get_production_plan_line", "get_production_plan_validation"}
)
POLICY = "demand-forecast-grounded-v1"
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
Snapshot = Annotated[DemandForecast | DemandBacktest, Field(discriminator="version")]
SNAPSHOT = TypeAdapter(Snapshot)
METHOD_LABELS = {
    "selected": "Прогнозы выбранных товаров и каналов",
    "last_week": "Последняя неделя",
    "mean_4": "Среднее четырёх недель",
    "seasonal_naive": "Та же неделя прошлого года",
}
AVAILABILITY_LABELS = {
    "snapshot": "Снимок, собранный к моменту решения",
    "retrospective": "Ретропроверка по датам операций",
    "synthetic": "Демонстрационные данные",
}
LIMITATION_LABELS = {
    "missing_recent_weeks": "Недостаточно данных за последние закрытые недели.",
    "missing_previous_season": "Нет сопоставимых недель прошлого года.",
}


class ForecastToolResult(Contract):
    text: str
    fact_count: int
    plan_id: str | None = None


def read_forecast_snapshot(path: Path) -> Snapshot:
    """Прочитать только готовый файл, который выбрал оператор."""
    try:
        with path.open("rb") as file:
            payload = file.read(MAX_SNAPSHOT_BYTES + 1)
        if len(payload) > MAX_SNAPSHOT_BYTES:
            raise ValueError("Файл прогноза превышает допустимый размер.")
        return SNAPSHOT.validate_json(payload)
    except (OSError, ValidationError):
        raise ValueError("Готовый снимок прогноза недоступен или повреждён.") from None


def forecast_summary(snapshot: Snapshot, sku: str | None = None) -> ForecastToolResult:
    if isinstance(snapshot, DemandBacktest) and not snapshot.runs:
        return ForecastToolResult(text="В снимке нет прогнозных окон.", fact_count=0)
    run = snapshot.runs[-1] if isinstance(snapshot, DemandBacktest) else snapshot
    selected = tuple(item for item in run.series if sku is None or item.sku == sku)
    if not selected:
        return ForecastToolResult(
            text="Указанный SKU отсутствует в снимке прогноза.", fact_count=0
        )
    lines = [
        f"**Прогноз продаж нетто**. Снимок {escape(run.forecast_id)}.",
        f"Неделя начала {run.target_start:%d.%m.%Y}, горизонт {run.horizon_weeks} нед., "
        f"дата отсечения {run.cutoff.decision_at:%d.%m.%Y}. "
        f"{AVAILABILITY_LABELS[run.cutoff.availability]}.",
    ]
    if isinstance(snapshot, DemandBacktest):
        lines.append("Показано последнее контрольное окно.")
    facts = 0
    for item in selected[:18]:
        values = [
            point.predicted_units
            for point in item.points
            if point.predicted_units is not None
        ]
        label = f"- {escape(item.sku)}. {METHOD_LABELS[item.method]}."
        if item.limitation:
            lines.append(f"{label} {LIMITATION_LABELS[item.limitation]}")
            continue
        volume = sum(values, Decimal(0))
        line = f"{label} Прогноз за период {volume:f} шт."
        if item.mae_units is not None:
            line += f" Средняя абсолютная ошибка {item.mae_units:.2f} шт. по {item.paired_weeks} нед."
        lines.append(line)
        facts += len(values)
    if len(selected) > 18:
        lines.append("Показаны первые 18 рядов. Для детализации укажите SKU.")
    return ForecastToolResult(text="\n\n".join(lines), fact_count=facts)


def forecast_parts(messages: Iterable[ModelMessage]) -> tuple[ToolReturnPart, ...]:
    return tuple(
        part
        for message in messages
        for part in message.parts
        if isinstance(part, ToolReturnPart)
        and (part.tool_name == TOOL_NAME or part.tool_name in PLAN_TOOL_NAMES)
    )


def is_forecast_request(text: str) -> bool:
    words = text.strip().lower().rstrip("?!")
    if words in {"прогноз", "покажи прогноз", "открой прогноз"}:
        return True
    return bool(re.search(r"\bпрогноз\w*\b", words)) and bool(
        re.search(r"спрос|продаж|товар|sku|снимок", words)
    )


def build_forecast_answer(messages: Iterable[ModelMessage]) -> GroundedAnswer:
    parts = forecast_parts(messages)
    if parts:
        try:
            data = ForecastToolResult.model_validate(parts[-1].content)
            return GroundedAnswer(
                text=data.text,
                status="source_based" if data.fact_count else "abstained",
                fact_count=data.fact_count,
                policy_version=POLICY,
            )
        except ValidationError:
            pass
    return GroundedAnswer(
        text="Для ответа нужен доступный сохранённый прогноз или план.",
        status="abstained",
        fact_count=0,
        policy_version=POLICY,
    )
