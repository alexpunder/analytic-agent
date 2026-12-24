"""Чтение рабочих отчётов РАСК. Календарные даты на проводе всегда 00:00Z."""

import asyncio
import json
import re
import threading
import time
from calendar import monthrange
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Self

import httpx

from src.integrations.marketplaces.rask_api import (
    BASE_URL,
    GENERAL,
    GENERAL_DELIVERY,
    GENERAL_FIELDS,
    MARKET_IDS,
    PREFIX,
    SELLER_FILTERS,
    SELLERS,
    WEEKLY,
    WEEKLY_FIELDS,
    RaskHttpError,
    _decode,
    _Sellers,
    _timestamp,
    _Weekly,
)
from src.integrations.marketplaces.rask_data import RaskError, sum_values

ART = PREFIX + "/reports/artikul"
OPIU = PREFIX + "/reports/opiu"
OPIU_FIELDS = {
    "revenue": "realizaciyaDoSppSum",
    "after_spp": "realizaciyaPosleSppSum",
    "realized_units": "itogoKolvoRealizovannogoTovaraSht",
    "sold_units": "prodazhiSht",
    "orders_units": "zakazySht",
    "returned_units": "vozvratySht",
    "commission": "komissiyaSum",
    "storage": "hranenieSum",
    "advertising": "vnutrennyayaReklamaSum",
    "cost": "sebestoimostSum",
    "ebitda": "operacionnayaPribylEbitdaSum",
    "tax": "nalogSum",
    "vat": "ndsSum",
    "logistics": "logistikaSum",
}
_LOCK = threading.Lock()
_NEXT = {}


async def pace(route):
    # Квота общая для запросов одной операции, включая параллельные вкладки.
    while True:
        with _LOCK:
            now = time.monotonic()
            delay = _NEXT.get(route, 0) - now
            if delay <= 0:
                _NEXT[route] = now + 3.1
                return
        await asyncio.sleep(delay)


def parse_day(text):
    if not isinstance(text, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T00:00:00Z", text
    ):
        raise RaskError("Неизвестный формат даты РАСК")
    return date.fromisoformat(text[:10])


def interval(row):
    end = row.end
    days = [end - timedelta(days=i) for i in range(end.weekday() + 1)]
    for day in days:
        if (row.periodName or "").endswith(f"({day:%d.%m}-{end:%d.%m})"):
            return day, end
    raise RaskError("Неподтверждённые границы отрезка недели РАСК")


def slices(start, end):
    while start <= end:
        last = min(end, start.replace(day=monthrange(start.year, start.month)[1]))
        yield start, last
        start = last + timedelta(days=1)


def general_cost(row):
    """Себестоимость реализации из «Общего» при подтверждённом составе выкупов."""
    sales = row.get("sebestoimostProdazhiSum")
    eaes = row.get("sebestoimostVykupovEaesSum")
    own = row.get("sebestoimostSamovykupovSum")
    if any(type(x) not in (int, Decimal) for x in (sales, eaes, own)) or own != 0:
        return None
    with localcontext() as ctx:
        ctx.prec = 64
        result = Decimal(sales) + Decimal(eaes)
        if not result.is_finite() or result.adjusted() > 20:
            return None
        return (
            result.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
            if result.as_tuple().exponent < -8
            else result
        )


def decode_record(row, fields):
    # Некоторые int64 в API сериализованы строкой.
    raw = dict(row)
    for k, key in fields.items():
        value = raw.get(key)
        if (
            isinstance(value, Decimal)
            and value.as_tuple().exponent < -8
            and not (k.endswith("_units") or k == "stock")
        ):
            try:
                raw[key] = value.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
            except ArithmeticError:
                raise RaskError("Недопустимая точность суммы РАСК") from None
    for field in (
        "realized_units",
        "sold_units",
        "returned_units",
        "orders_units",
        "stock",
    ):
        key = fields.get(field)
        if (
            fields is not GENERAL_FIELDS
            and key
            and isinstance(raw.get(key), str)
            and re.fullmatch("-?[0-9]+", raw[key])
        ):
            raw[key] = int(raw[key])
    try:
        values = _decode(raw, fields)
    except ValueError:
        raise RaskError("Некорректные числа в ответе РАСК") from None
    if values.revenue is None or values.realized_units is None:
        raise RaskError("Нет суммы или количества реализации РАСК")
    return values


class LiveRask:
    def __init__(self, key, *, transport=None):
        self.key = key.get_secret_value().strip()
        if not self.key or not self.key.isascii() or not self.key.isprintable():
            raise RaskError("Укажите RASK_API_KEY в .env")
        from src.core.timing import begin, received

        self.http = httpx.AsyncClient(
            event_hooks={"request": [begin], "response": [received("rask_http")]},
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            timeout=40,
        )
        self.throttle = transport is None
        self.memo = {}

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args):
        await self.http.aclose()

    async def read(self, route, params=None):
        if route not in (ART, ART + "/filters", OPIU, GENERAL, WEEKLY, SELLERS):
            raise RaskError("Неизвестный отчёт РАСК")
        kwargs = {"json": params} if route == ART else {"params": params}
        for attempt in range(3):
            if self.throttle:
                await pace(route)
            try:
                async with self.http.stream(
                    "POST" if route == ART else "GET",
                    BASE_URL + route,
                    headers={"X-API-Key": self.key},
                    **kwargs,
                ) as response:
                    code = response.status_code
                    if code in (429, 502, 503, 504) and attempt < 2:
                        wait = response.headers.get("Retry-After", "4")
                        if not wait.isdecimal() or len(wait) > 3 or int(wait) > 120:
                            raise RaskHttpError(code)
                        await asyncio.sleep(max(1, int(wait)))
                        continue
                    if code != 200:
                        raise RaskHttpError(code)
                    body = bytearray()
                    async for chunk in response.aiter_bytes(65536):
                        body.extend(chunk)
                        if len(body) > 4 * 1024 * 1024:
                            raise RaskError("Превышен размер страницы РАСК")
                    data = json.loads(body, parse_float=Decimal)
                    if not isinstance(data, dict) or (
                        route not in (SELLERS, ART + "/filters")
                        and data.get("currency") != "RUB"
                    ):
                        raise RaskError("Проверьте валюту и формат отчёта РАСК")
                    return data
            except httpx.HTTPError:
                if attempt == 2:
                    raise RaskError("Соединение с РАСК недоступно") from None
                await asyncio.sleep(1 + attempt)
            except (json.JSONDecodeError, UnicodeError):
                raise RaskError("Ошибка формата ответа РАСК") from None

    async def sellers(self):
        try:
            rows = _Sellers.model_validate(await self.read(SELLERS)).sellers
        except ValueError as exc:
            if isinstance(exc, RaskError):
                raise
            raise RaskError("Некорректный список кабинетов РАСК") from None
        found = {}
        for market, num in MARKET_IDS.items():
            ids = {r.foreignSellerId for r in rows if r.marketplaceId == num}
            if len(ids) > 1:
                raise RaskError(f"РАСК · {market} — выберите ключ с одним кабинетом")
            if ids:
                found[market] = ids.pop()
        if not found:
            raise RaskError("Ключ не открывает поддерживаемые кабинеты")
        return found

    async def articles(self, market, seller):
        data = await self.read(ART + "/filters", {SELLER_FILTERS[market]: seller})
        values = data.get("artikulsPostavschika")
        if not isinstance(values, list) or any(
            not isinstance(x, str) or len(x) > 250 for x in values
        ):
            raise RaskError("Некорректный справочник артикулов РАСК")
        return tuple(sorted({x for x in values if x.strip()}, key=str.casefold))

    async def weekly(self, market, seller, start, end, *, article=None, category=None):
        """Вернуть точные отрезки, в том числе на стыках месяцев и лет."""
        params = [(SELLER_FILTERS[market], seller), ("currency", "RUB")]
        if article:
            params.append(("artikulsPostavschika", article))
        if category:
            params.append(("predmets", category))
        ends = set()
        day = start
        while day <= end:
            stop = min(
                end,
                day + timedelta(days=6 - day.weekday()),
                day.replace(day=monthrange(day.year, day.month)[1]),
            )
            ends.add(stop)
            day = stop + timedelta(days=1)
        result = {}
        ordered = sorted(ends)
        for offset in range(0, len(ordered), 40):
            group = ordered[offset : offset + 40]
            raw = await self.read(
                WEEKLY, params + [("dateEndWeekWb", _timestamp(d)) for d in group]
            )
            # При отсутствии продаж сервис может не вернуть список periods.
            if not raw.get("details"):
                continue
            try:
                parsed = _Weekly.model_validate(raw)
                for row in parsed.details:
                    if row.end not in group:
                        raise RaskError("Посторонняя дата в отчёте РАСК")
                    first, last = interval(row)
                    if first >= start and last <= end:
                        if first in result:
                            raise RaskError("Повтор отрезка недели РАСК")
                        result[first] = (
                            last,
                            decode_record(row.model_extra, WEEKLY_FIELDS),
                        )
            except ValueError as exc:
                if isinstance(exc, RaskError):
                    raise
                raise RaskError("Не удалось проверить недельный ответ РАСК") from None
        return result

    async def months(self, market, seller):
        if (market, seller) not in self.memo:
            data = await self.read(
                OPIU, [(SELLER_FILTERS[market], seller), ("currency", "RUB")]
            )
            months = {}
            for row in data.get("opiu", []):
                start = parse_day(row["nachaloMes"])
                if start in months or start.day != 1:
                    raise RaskError("Неоднозначный месяц ОПиУ")
                values = decode_record(row, OPIU_FIELDS)
                expenses = (
                    "commission",
                    "logistics",
                    "advertising",
                    "tax",
                    "vat",
                    "storage",
                    "cost",
                )
                months[start] = values.model_copy(
                    update={
                        k: -getattr(values, k)
                        for k in expenses
                        if getattr(values, k) is not None
                    }
                )
            if len(months) != data.get("total", len(months)):
                raise RaskError("Неполный список месяцев ОПиУ")
            self.memo[market, seller] = months
        return self.memo[market, seller]

    async def general(self, market, seller, start, end):
        data = await self.read(
            GENERAL,
            [
                (SELLER_FILTERS[market], seller),
                ("currency", "RUB"),
                ("dateStart", _timestamp(start)),
                ("dateEnd", _timestamp(end)),
                ("deliveryMethod", GENERAL_DELIVERY),
            ],
        )
        days = {parse_day(row["date"]): row for row in data.get("details", [])}
        if (
            not days
            or len(days) != len(data["details"])
            or min(days) != start
            or max(days) != end
            or len(days) != (end - start).days + 1
        ):
            raise RaskError("Дневной отчёт РАСК не покрывает все даты")
        values = decode_record(data["banner"], GENERAL_FIELDS)
        return values.model_copy(update={"cost": general_cost(data["banner"])}), days

    async def period(self, market, seller, start, end, *, calendar):
        notes = []
        points = []
        if calendar:
            months = await self.months(market, seller)
            # Отрезки РАСК заканчиваются и в воскресенье, и на границе месяца.
            # Один пакет на несколько месяцев, покрытие проверяем для каждого.
            try:
                parts = await self.weekly(market, seller, start, end)
            except RaskError:
                parts = {}
            for a, b in slices(start, end):
                base = (
                    months.get(a)
                    if a.day == 1 and b.day == monthrange(a.year, a.month)[1]
                    else None
                )
                detail = combine(parts, a, b)
                basis = "По неделям"
                if detail is None:
                    try:
                        detail, _ = await self.general(market, seller, a, b)
                        basis = "Общий"
                    except (RaskError, KeyError, ValueError, TypeError):
                        if base is None:
                            raise
                if base is None:
                    value = detail
                    notes.append(basis)
                elif detail is None:
                    value = base
                    notes.append("ОПиУ без полной детализации заказов и прибыли")
                else:
                    # ОПиУ содержит EBITDA и чистую прибыль. Это другие показатели.
                    changes = {"profit": detail.profit}
                    if (
                        detail.orders_units is not None
                        and detail.orders_value is not None
                    ):
                        changes.update(
                            orders_units=detail.orders_units,
                            orders_value=detail.orders_value,
                        )
                        if (
                            base.orders_units is not None
                            and base.orders_units != detail.orders_units
                        ):
                            notes.append(
                                f"{a:%m.%Y} заказы в ОПиУ {base.orders_units} шт., в «{basis}» {detail.orders_units} шт."
                            )
                    value = base.model_copy(update=changes)
                    notes.append(f"ОПиУ, заказы и операционная прибыль из «{basis}»")
                points.append((a, value))
        else:
            parts = await self.weekly(market, seller, start, end)
            value = combine(parts, start, end)
            if value is None:
                raise RaskError("Неделя РАСК закрыта не полностью")
            points.append((start, value))
            notes.append("По неделям")
        return (
            sum_values([v for _, v in points]),
            ", ".join(dict.fromkeys(notes)),
            points,
        )

    async def products(self, market, seller, start, end):
        """Постраничное чтение с устойчивой сортировкой без дублирования вариантов."""
        rows = []
        total = None
        seen = set()
        for page in range(1, 501):
            data = await self.read(
                ART,
                {
                    SELLER_FILTERS[market]: [seller],
                    "currency": "RUB",
                    "dateStart": _timestamp(start),
                    "dateEnd": _timestamp(end),
                    "deliveryMethod": GENERAL_DELIVERY,
                    "limit": 100,
                    "page": page,
                    "isDetails": False,
                    "orderBy": [
                        {"aobv2Type": k, "sortBy": "SORTBY_ASC"}
                        for k in ("AOBV2ArtikulPostavschika", "AOBV2ProductID")
                    ],
                },
            )
            batch = data.get("reports", [])
            if total is None:
                total = data.get("total")
            if (
                type(total) is not int
                or total != data.get("total")
                or not 0 <= total <= 50000
                or not isinstance(batch, list)
                or len(batch) != min(100, total - len(rows))
            ):
                raise RaskError("Неполная или изменившаяся страница товаров РАСК")
            for r in batch:
                if (
                    not isinstance(r, dict)
                    or r.get("marketplaceId") != MARKET_IDS[market]
                ):
                    raise RaskError("Посторонняя площадка в ответе РАСК")
                signature = json.dumps(r, sort_keys=True, default=str)
                if signature in seen:
                    raise RaskError("Повтор строки РАСК при пагинации")
                seen.add(signature)
                rows.append(r)
            if len(rows) == total:
                return rows
        raise RaskError("Превышен лимит товарного отчёта РАСК")


def combine(parts, start, end):
    values = []
    day = start
    while day <= end:
        if day not in parts:
            return None
        stop, row = parts[day]
        if stop < day or stop > end:
            return None
        values.append(row)
        day = stop + timedelta(days=1)
    if sum(1 for a in parts if start <= a <= end) != len(values):
        return None
    return sum_values(values)
