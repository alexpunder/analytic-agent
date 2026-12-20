"""Общие точные типы контрактов; без соединений и бизнес-расчётов."""

import re
from datetime import date
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _exact(value):
    if type(value) not in (int, str, Decimal):
        raise ValueError(
            "Нужно Decimal, целое или десятичная строка; float/bool запрещены"
        )
    return value


def _date(value):
    if type(value) is date or (
        isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)
    ):
        return value
    raise ValueError("Нужна календарная дата YYYY-MM-DD, без времени/epoch")


ID = Annotated[str, Field(min_length=1, max_length=100, pattern=r"^\S+$")]
Text = Annotated[str, Field(min_length=1, max_length=500)]
Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
Exact = Annotated[
    Decimal,
    BeforeValidator(_exact, json_schema_input_type=int | str),
    Field(max_digits=30, decimal_places=8, allow_inf_nan=False),
]
Date = Annotated[date, BeforeValidator(_date)]


def require_unique(values, label: str) -> None:
    if len(values) != len(set(values)):
        raise ValueError(f"Повтор ID: {label}")
