"""Строгий разбор ответов OData без потери точности."""

import json
from decimal import Decimal


class OneCError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__("Некорректный ответ 1С")


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Повтор JSON-ключа")
        result[key] = value
    return result


def _reject_constant(_):
    raise ValueError("Неконечное JSON-число")


def decode_json_object(body: str | bytes) -> dict:
    """Разобрать JSON без float, NaN, повторных ключей и предположений о датах.

    Возвращает исходный объект; даты, в том числе с Z, остаются строками до
    проверки схемы. Ошибка не содержит исходное тело или пути базы.
    """
    try:
        result = json.loads(
            body.removeprefix("\ufeff") if isinstance(body, str) else body,
            parse_float=Decimal,
            parse_constant=_reject_constant,
            object_pairs_hook=_object,
        )
        if not isinstance(result, dict):
            raise ValueError()
        return result
    except (ValueError, UnicodeError, RecursionError):
        raise OneCError("contract") from None
