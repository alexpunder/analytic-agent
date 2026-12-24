"""Переносимые сообщения рабочего чата. В истории нет PDF и объектов интерфейса."""

import re
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from src.memory.models import Conversation
from src.reports.owners.summary import ForecastRef, ProductAction


class Table(BaseModel):
    headers: list[str]
    rows: list[list[str]]


class Chart(BaseModel):
    title: str
    unit: str
    # Точные значения в JSON. В числа с плавающей точкой их преобразует только виджет.
    series: dict[str, dict[str, str | None]]
    forecast_label: str | None = None
    kind: Literal["bar", "line"] | None = None
    caption: str = ""


class Highlight(BaseModel):
    label: str
    value: str
    unit: str
    signed: bool = False


class Message(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str = Field(default_factory=lambda: str(uuid4()))
    role: Literal["assistant", "user"]
    content: str = ""
    owner_report_id: str | None = None
    product_action: ProductAction | None = None
    forecast_ref: ForecastRef | None = None
    attachment: bool = False
    document_name: str | None = None
    evidence: list[dict] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    tables: list[Table] = Field(default_factory=list)
    highlights: list[Highlight] = Field(default_factory=list)
    plots: list[Chart] = Field(default_factory=list)
    failed: bool = False
    pending: bool = False
    period_question_id: str | None = None
    model_usage: dict[str, int] | None = None

    def saved(self):
        return self.model_dump(mode="json", exclude_none=True, exclude_defaults=True)


def new_dialog(title="Новый диалог"):
    return Conversation(id=str(uuid4()), title=title)


def visible_text(text):
    """Оставить внутренние ссылки в метаданных сохранённого сообщения."""
    text = re.sub(r"\s+`[a-f0-9]{64}`", "", text)
    return re.sub(r"\s*ID: `[^\n`]+`\.", "", text)


def assistant_message(answer, status, view):
    message = Message(
        role="assistant",
        content=visible_text(answer),
        model_usage=status.model_usage,
        procedure=status.procedure,
        corrections=status.corrections,
        model_draft=status.model_draft,
        grounding={
            "policy": status.grounding_policy,
            "status": status.grounding_status,
            "fact_count": status.fact_count,
        },
    )
    if view and view.run and view.run.status == "ready":
        message.owner_report_id = view.run.id
        message.product_action = view.product_action
        message.forecast_ref = view.forecast_ref
        message.attachment = bool(
            view.product_action and view.product_action.kind == "pdf"
        )
    return message
