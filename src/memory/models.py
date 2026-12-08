"""Контракты памяти. Факты не являются инструкциями агенту."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai.messages import ModelMessage


class MemoryFact(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    namespace: str = Field(default="preferences", min_length=1, max_length=100)
    key: str = Field(min_length=1, max_length=100)
    value: str = Field(min_length=1, max_length=2000)
    source: str = Field(min_length=1, max_length=500)


class StoredFact(MemoryFact):
    created_at: datetime
    updated_at: datetime


class ConversationSummary(BaseModel):
    id: str
    title: str
    updated_at: datetime


class Conversation(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    title: str = Field(min_length=1, max_length=200)
    messages: list[dict[str, Any]] = Field(default_factory=list)
    history: list[ModelMessage] = Field(default_factory=list)
