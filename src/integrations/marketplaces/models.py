"""Базовые контракты РАСК."""

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictInt,
    model_validator,
)


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _exact(value):
    if type(value) not in (str, int, Decimal):
        raise ValueError("Нужно точное значение без float/bool")
    return value


Exact = Annotated[
    Decimal,
    BeforeValidator(_exact, json_schema_input_type=int | str),
    Field(allow_inf_nan=False, max_digits=30, decimal_places=8),
]
