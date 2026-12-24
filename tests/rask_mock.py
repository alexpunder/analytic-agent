"""Локальный проверочный транспорт по синтетическим книгам."""

import json
from datetime import date, datetime, timedelta
from decimal import Decimal

import httpx

from src.integrations.marketplaces.rask_api import (
    GENERAL,
    GENERAL_DELIVERY,
    GENERAL_FIELDS,
    GENERAL_INTS,
    GENERAL_REQUIRED,
    MARKET_IDS,
    MAX_WEEKS,
    MOSCOW,
    SELLER_FILTERS,
    SELLERS,
    WEEKLY,
    WEEKLY_FIELDS,
    _timestamp,
)
from src.integrations.marketplaces.rask_data import (
    RaskValues,
    sum_values,
)
from src.integrations.marketplaces.rask_xlsm import RaskInput

MOCK_KEY = "local-rask-workbook"


def _day(value: str) -> date:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Нужна дата с часовым поясом")
    return parsed.astimezone(MOSCOW).date()


def _json_value(value) -> str:
    """Сериализовать Decimal числом JSON без преобразования в float."""
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, dict):
        return (
            "{"
            + ",".join(json.dumps(k) + ":" + _json_value(v) for k, v in value.items())
            + "}"
        )
    if isinstance(value, list):
        return "[" + ",".join(map(_json_value, value)) + "]"
    return json.dumps(value, ensure_ascii=False)


def _encode(values: RaskValues, keys: dict[str, str]) -> dict:
    return {
        key: str(value) if keys is GENERAL_FIELDS and field in GENERAL_INTS else value
        for field, key in keys.items()
        if (value := getattr(values, field)) is not None
    }


def _period(end: date) -> dict:
    start = end - timedelta(days=6)
    return {
        "dateEndWeekWb": _timestamp(end),
        "periodName": f"{end.isocalendar().week} ({start:%d.%m}-{end:%d.%m})",
    }


class RaskMock:
    """HTTP-ответы по кабинету и неделям из загруженных книг, без сети."""

    def __init__(self, inputs: tuple[RaskInput, ...]):
        self.books = {
            (SELLER_FILTERS[item.marketplace], item.spec.seller_id): item.book
            for item in inputs
            if item.book is not None
        }

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Обслужить только документированные маршруты отчётного пилота."""
        if request.url.host != "portal.rask.pro" or request.url.scheme != "https":
            return self._error(404, "Неизвестный адрес API")
        if (
            request.headers.get("X-API-Key") != MOCK_KEY
            or "Authorization" in request.headers
        ):
            return self._error(401, "Недействительный ключ")
        path, params = request.url.path, request.url.params
        if path not in {SELLERS, WEEKLY, GENERAL}:
            return self._error(404, "Маршрут недоступен в пилоте")
        if request.method != "GET":
            return self._error(405, "Ожидается GET")
        if path == SELLERS:
            if params:
                return self._error(400, "Запрос кабинетов без параметров")
            return httpx.Response(
                200,
                json={
                    "sellers": [
                        {"foreignSellerId": seller, "marketplaceId": MARKET_IDS[market]}
                        for market, parameter in SELLER_FILTERS.items()
                        for key, seller in self.books
                        if key == parameter
                    ]
                },
            )
        selected = [
            (key, seller)
            for key in SELLER_FILTERS.values()
            for seller in params.get_list(key)
        ]
        valid = {"currency", *SELLER_FILTERS.values()}
        valid.update(
            {"dateEndWeekWb"}
            if path == WEEKLY
            else {"dateStart", "dateEnd", "deliveryMethod"}
        )
        if (
            not selected
            or len(set(selected)) != len(selected)
            or set(params) - valid
            or any(
                len(params.get_list(key)) > 1
                for key in valid - {*SELLER_FILTERS.values(), "dateEndWeekWb"}
            )
            or params.get("currency", "RUB") != "RUB"
        ):
            return self._error(400, "Некорректные или неподдерживаемые параметры")
        if any(key not in self.books for key in selected):
            return self._error(403, "Кабинет недоступен")
        indexes = [
            {week.end: week.values for week in self.books[key].weeks}
            for key in selected
        ]
        common = set.intersection(*(set(index) for index in indexes))
        try:
            if path == WEEKLY:
                requested = [_day(s) for s in params.get_list("dateEndWeekWb")]
                if (
                    len(requested) > MAX_WEEKS
                    or len(set(requested)) != len(requested)
                    or any(day.weekday() != 6 for day in requested)
                ):
                    raise ValueError
                days = sorted(common.intersection(requested) if requested else common)
                payload = {
                    "currency": "RUB",
                    "periods": [_period(day) for day in days],
                    "details": [
                        _period(day)
                        | _encode(
                            sum_values([idx[day] for idx in indexes], same_date=True),
                            WEEKLY_FIELDS,
                        )
                        for day in days
                    ],
                }
            else:
                payload = self._general(params, common, indexes)
        except ValueError:
            return self._error(
                400,
                "Ожидается период из полных недель и поддерживаемый способ доставки",
            )
        return httpx.Response(
            200,
            content=_json_value(payload),
            headers={"Content-Type": "application/json"},
        )

    @staticmethod
    def _general(params, common, indexes) -> dict:
        start, end = (_day(params.get(name, "")) for name in ("dateStart", "dateEnd"))
        if (
            params.get("deliveryMethod") != GENERAL_DELIVERY
            or start.weekday() != 0
            or end.weekday() != 6
            or not 0 <= (end - start).days < MAX_WEEKS * 7
        ):
            raise ValueError
        days = [start + timedelta(days=6 + i) for i in range(0, (end - start).days, 7)]
        payload = {"currency": "RUB"}
        if set(days).issubset(common):
            values = sum_values([idx[day] for day in days for idx in indexes])
            if all(getattr(values, field) is not None for field in GENERAL_REQUIRED):
                payload["banner"] = _encode(values, GENERAL_FIELDS)
        return payload

    @staticmethod
    def _error(status: int, message: str) -> httpx.Response:
        return httpx.Response(status, json={"error": message})
