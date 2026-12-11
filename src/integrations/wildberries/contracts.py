"""Локальные фрагменты официальной OpenAPI 3.0.1, без загрузки внешних $ref."""

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from openapi_schema_validator import OAS30Validator

ASSETS = Path(__file__).parent / "assets"


@lru_cache(maxsize=1)
def contracts() -> dict:
    return json.loads((ASSETS / "contracts.json").read_text(encoding="utf-8"))


def validate(schema: dict, value: Any) -> None:
    validator = OAS30Validator(schema, format_checker=OAS30Validator.FORMAT_CHECKER)
    if next(validator.iter_errors(value), None) is not None:
        raise ValueError("Данные не соответствуют локальному контракту OpenAPI WB")


def endpoint(kind: str) -> dict:
    return contracts()["endpoints"][kind]


def validate_response(kind: str, payload: Any) -> None:
    validate(endpoint(kind)["response"], payload)
