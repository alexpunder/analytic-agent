"""Локальные проверки без внешних $ref: snapshots OpenAPI ЯМ и предоставленного Ozon."""

import json
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from importlib.resources import files

from jsonschema import FormatChecker
from openapi_schema_validator import OAS30Validator, oas30_format_checker

_OZON_FORMAT_CHECKER = FormatChecker()
_OZON_FORMAT_CHECKER.checkers = dict(oas30_format_checker.checkers)


@_OZON_FORMAT_CHECKER.checks("double")
def _exact_double(value):
    """Проверять JSON number после точного Decimal-декодирования, без float-конверсии."""
    if type(value) not in (int, float, Decimal):
        return False
    try:
        number = Decimal(str(value))
        return number.is_finite() and number.copy_abs() <= Decimal(
            "1.7976931348623157e308"
        )
    except InvalidOperation:
        return False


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


@lru_cache(maxsize=1)
def ozon_snapshot() -> dict:
    """Прочитать неизменённые ограничения выбранных Ozon схем и журнал enum:null."""
    return json.loads(
        files("src.integrations.marketplaces")
        .joinpath("assets/ozon_contracts.json")
        .read_text(encoding="utf-8")
    )


def validate_ozon(
    kind: str, payload: dict | None, *, response_status: int | None = None
) -> None:
    """Проверить выбранный Ozon request/response; optional поля не становятся обязательными.

    Для accrual_types тело отсутствует. Проверка не доказывает актуальность метода,
    корректность денежной интерпретации и полноту схемы файла из report/info.
    """
    endpoint = ozon_snapshot()["endpoints"][kind]
    schema = (
        endpoint["request"]
        if response_status is None
        else endpoint["responses"][str(response_status)]
    )
    if schema is None:
        if payload is not None:
            raise ValueError("У метода не заявлено тело запроса")
        return
    OAS30Validator(schema, format_checker=_OZON_FORMAT_CHECKER).validate(payload)
