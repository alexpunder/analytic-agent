"""Локальные проверки без внешних $ref: официальный snapshot ЯМ и проекция Ozon."""

import json
from functools import lru_cache
from importlib.resources import files

from openapi_schema_validator import OAS30Validator, oas30_format_checker


@lru_cache(maxsize=1)
def yandex_contracts() -> dict:
    """Прочитать выбранные локальные схемы ЯМ; это snapshot, не проверка рабочего кабинета."""
    return json.loads(
        files("src.integrations.marketplaces")
        .joinpath("assets/yandex_contracts.json")
        .read_text(encoding="utf-8")
    )["endpoints"]


def validate_yandex(
    kind: str, payload: dict, *, response_status: int | None = None
) -> None:
    """Проверить request либо response выбранного метода по локальной OpenAPI.

    Проверка схемы не доказывает семантику скидок, доступность периода или полноту
    скачанного отчёта. Дополнительные runtime-ограничения проверяет planner/client.
    """
    endpoint = yandex_contracts()[kind]
    schema = (
        endpoint["request"]
        if response_status is None
        else endpoint["responses"][str(response_status)]
    )
    OAS30Validator(schema, format_checker=oas30_format_checker).validate(payload)
