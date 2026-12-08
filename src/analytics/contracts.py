"""Базовый контракт результата аналитического инструмента."""

from datetime import date
from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, Field, model_validator


class AnalysisPeriod(BaseModel):
    start: date
    end: date

    @model_validator(mode="after")
    def validate_order(self) -> Self:
        if self.end < self.start:
            raise ValueError("Конец периода не может быть раньше начала")
        return self


class AnalysisResult[T](BaseModel):
    """Данные должны иметь собственную схему; денежные поля — Decimal/копейки."""

    run_id: str = Field(min_length=1)
    source: str = Field(min_length=1)
    retrieved_at: AwareDatetime
    methodology_version: str = Field(min_length=1)
    period: AnalysisPeriod
    status: Literal["complete", "partial", "unavailable"]
    data: T | None
    warnings: list[str] = Field(default_factory=list)
