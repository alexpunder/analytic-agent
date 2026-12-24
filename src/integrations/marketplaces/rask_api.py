"""REST-клиент Раска и локальный транспорт для отчётного контура."""

import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

import httpx
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from src.integrations.marketplaces.rask_data import (
    Marketplace,
    RaskError,
    RaskValues,
    RaskWeek,
    SellerId,
    sum_values,
)
from src.integrations.marketplaces.rask_xlsm import RaskInput

BASE_URL = "https://portal.rask.pro"
PREFIX = "/api/b2b/v1"
SELLERS = f"{PREFIX}/sellers"
WEEKLY = f"{PREFIX}/reports/artikul/weekly-statistic"
GENERAL = f"{PREFIX}/reports/artikul/statistic"
GENERAL_DELIVERY = "ARTIKUL_REPORT_DELIVERY_METHOD_GENERAL"
MOCK_KEY = "local-rask-workbook"
MOSCOW = ZoneInfo("Europe/Moscow")
SELLER_FILTERS = {"wb": "wbSellerIds", "ozon": "ozonSellerIds", "yandex": "ymSellerIds"}
MARKET_IDS = {"wb": 2, "ozon": 1, "yandex": 3}
WEEKLY_FIELDS = {
    "revenue": "realizatsiyaDoSppSum",
    "realized_units": "realizatsiyaSht",
    "orders_units": "zakazySht",
    "orders_value": "zakazyDoSppSum",
    "delivered_units": "dostavkiSht",
    "sold_units": "prodazhiSht",
    "returned_units": "vozvratySht",
    "stock": "ostatkiNaSkladakhSht",
    "after_spp": "realizatsiyaPosleSppSum",
    "sales_after_spp": "prodazhiPosleSppSum",
    "returns_after_spp": "vozvratyPosleSppSum",
    "eaes_after_spp": "vykupyEaesPosleSppSum",
    "commission": "komissiyaFakticheskayaSum",
    "logistics": "logistikaSum",
    "storage": "hranenieSum",
    "advertising": "reklamaSum",
    "tax": "nalogSum",
    "vat": "ndsSum",
    "cost": "sebestoimostRealizovannogoTovaraSum",
    "profit": "operatsionnayaPribylSum",
}
GENERAL_FIELDS = {
    "revenue": "vsyaStoimostRealizovannogoTovaraDoSppSum",
    "realized_units": "realizatsiyaSht",
    "orders_units": "zakazySht",
    "orders_value": "zakazySum",
    "sales_after_spp": "prodazhiPosleSppSum",
    "returns_after_spp": "vozvratyPosleSppSum",
    "eaes_after_spp": "vykupyEaesPosleSppSum",
    "logistics": "logistikaSum",
    "tax": "nalogSum",
    "vat": "ndsSum",
    "profit": "operatsionnayaPribylSum",
}
GENERAL_INTS = {"realized_units", "orders_units"}
GENERAL_REQUIRED = {"sales_after_spp", "returns_after_spp", "eaes_after_spp"}
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_WEEKS = 1024


class _WireModel(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class RaskSeller(_WireModel):
    foreignSellerId: SellerId
    marketplaceId: Annotated[int, Field(strict=True, gt=0)]


class _Sellers(_WireModel):
    sellers: tuple[RaskSeller, ...] = Field(max_length=2500)


class _WeekPeriod(_WireModel):
    dateEndWeekWb: AwareDatetime
    periodName: str | None = None

    @property
    def end(self) -> date:
        return self.dateEndWeekWb.astimezone(MOSCOW).date()


class _WeekRow(_WeekPeriod):
    model_config = ConfigDict(extra="allow", frozen=True)

    def values(self) -> RaskValues:
        return _decode(self.model_extra or {}, WEEKLY_FIELDS)


class _Weekly(_WireModel):
    currency: Literal["RUB"]
    details: tuple[_WeekRow, ...] = Field(default=(), max_length=MAX_WEEKS)
    periods: tuple[_WeekPeriod, ...] = Field(default=(), max_length=MAX_WEEKS)

    @model_validator(mode="after")
    def distinct(self):
        ends = tuple(row.end for row in self.details)
        available = tuple(row.end for row in self.periods)
        if (
            len(set(ends)) != len(ends)
            or len(set(available)) != len(available)
            or not set(ends).issubset(available)
        ):
            raise ValueError("Несогласованные недели в ответе Раска")
        return self


class _General(_WireModel):
    currency: Literal["RUB"]
    banner: dict | None = None


class RaskHttpError(RaskError):
    """Код ошибки Раска без тел ответа и значений учётных данных."""

    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__(f"API Раска вернул HTTP {status_code}")


class RaskClient:
    """Клиент отчётов. Для пилота вызывается с локальным MockTransport."""

    def __init__(self, http: httpx.AsyncClient, api_key: str):
        if not api_key:
            raise RaskError("Для API Раска нужен ключ")
        self.http = http
        self.headers = {"X-API-Key": api_key}

    async def sellers(self) -> tuple[RaskSeller, ...]:
        """Получить доступные ключу кабинеты, включая идентификатор площадки."""
        return (await self._get(SELLERS, _Sellers)).sellers

    async def weekly(
        self, market: Marketplace, seller_id: SellerId, ends: tuple[date, ...]
    ) -> tuple[RaskWeek, ...]:
        """Получить недельные значения в RUB для явно выбранного кабинета."""
        if (
            not ends
            or len(set(ends)) != len(ends)
            or any(d.weekday() != 6 for d in ends)
        ):
            raise RaskError("Для запроса Раска нужны уникальные даты воскресений")
        params = [(SELLER_FILTERS[market], seller_id), ("currency", "RUB")]
        params.extend(("dateEndWeekWb", _timestamp(day)) for day in ends)
        answer = await self._get(WEEKLY, _Weekly, params)
        if any(
            period.end not in ends
            or (
                period.periodName
                and not period.periodName.endswith(
                    f"({period.end - timedelta(days=6):%d.%m}-{period.end:%d.%m})"
                )
            )
            for period in answer.details
        ):
            raise RaskError("Ответ Раска содержит незапрошенную неделю")
        try:
            return tuple(
                RaskWeek(start=row.end - timedelta(days=6), values=row.values())
                for row in answer.details
            )
        except ValueError:
            raise RaskError("Некорректное значение в недельном ответе Раска") from None

    async def general(
        self, market: Marketplace, seller_id: SellerId, start: date, end: date
    ) -> RaskValues | None:
        """Прочитать итог «Общий» в RUB. None означает отсутствие banner."""
        if start > end:
            raise RaskError("Неверные границы отчёта Раска")
        params = [
            (SELLER_FILTERS[market], seller_id),
            ("currency", "RUB"),
            ("dateStart", _timestamp(start)),
            ("dateEnd", _timestamp(end)),
            ("deliveryMethod", GENERAL_DELIVERY),
        ]
        answer = await self._get(GENERAL, _General, params)
        if answer.banner is None:
            return None
        if any(answer.banner.get(GENERAL_FIELDS[f]) is None for f in GENERAL_REQUIRED):
            raise RaskError("В итоге Раска отсутствует обязательная сумма после СПП")
        try:
            return _decode(answer.banner, GENERAL_FIELDS)
        except ValueError:
            raise RaskError("Некорректное значение в отчёте «Общий»") from None

    async def _get[T: _WireModel](self, route: str, model: type[T], params=None) -> T:
        try:
            async with self.http.stream(
                "GET",
                BASE_URL + route,
                headers=self.headers,
                params=params,
                follow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    raise RaskHttpError(response.status_code)
                body = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                    body.extend(chunk)
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise RaskError("API Раска превысил лимит размера ответа")
        except httpx.HTTPError:
            raise RaskError("API Раска недоступен") from None
        try:
            return model.model_validate(json.loads(body, parse_float=Decimal))
        except ValueError:
            raise RaskError("Ответ API Раска не соответствует Swagger") from None


def _decode(payload: dict, fields: dict[str, str]) -> RaskValues:
    data = {}
    for field, key in fields.items():
        if key not in payload:
            continue
        value = payload[key]
        if fields is GENERAL_FIELDS and field in GENERAL_INTS:
            if (
                not isinstance(value, str)
                or not value.lstrip("-").isascii()
                or not value.lstrip("-").isdigit()
            ):
                raise ValueError("Ожидается строка int64")
            value = int(value)
        elif type(value) not in (int, Decimal):
            raise ValueError("Ожидается JSON-число")
        data[field] = value
    return RaskValues(**data)


def _timestamp(day: date) -> str:
    return f"{day.isoformat()}T00:00:00Z"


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
