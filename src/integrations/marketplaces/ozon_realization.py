"""Дневная реализация Ozon в ценах продавца, по строкам полученных товаров."""

import hashlib
from datetime import date, timedelta
from decimal import Decimal, localcontext

import httpx
from pydantic import Field, StrictInt, ValidationError

from src.integrations.marketplaces.models import Contract, Exact, Window
from src.integrations.marketplaces.native import NativeSourceError, _json, _read

ROUTE = "/v1/finance/realization/by-day"
OZON_REALIZATION_VERSION = "ozon-daily-realization-seller-v1"


class OzonRealization(Contract):
    snapshot_id: str
    revenue: Exact
    units: int


class _Quantity(Contract):
    model_config = {"extra": "ignore", "frozen": True}
    quantity: StrictInt = Field(ge=0)


class _Row(Contract):
    model_config = {"extra": "ignore", "frozen": True}
    number: StrictInt = Field(alias="rowNumber", ge=0)
    price: Exact = Field(alias="seller_price_per_instance", ge=0)
    delivered: _Quantity | None = Field(default=None, alias="delivery_commission")
    returned: _Quantity | None = Field(default=None, alias="return_commission")


async def collect_ozon_realization(
    window: Window,
    *,
    as_of: date,
    client_id: str,
    api_key: str,
    transport: httpx.MockTransport | None = None,
) -> OzonRealization:
    """Использовать дату отчёта, явную цену продавца и раздельные количества."""
    if not client_id or not api_key or (window.end - window.start).days != 6:
        raise NativeSourceError("ozon_realization_configuration")
    if transport is None and (
        not 1 <= (as_of - window.end).days or (as_of - window.start).days > 32
    ):
        raise NativeSourceError("ozon_realization_day_unavailable")
    digest = hashlib.sha256(f"{OZON_REALIZATION_VERSION}/{client_id}/{window}".encode())
    revenue, units = Decimal(0), 0
    async with httpx.AsyncClient(
        base_url="https://api-seller.ozon.ru",
        transport=transport,
        follow_redirects=False,
        trust_env=False,
        timeout=12,
    ) as client:
        for offset in range(7):
            day = window.start + timedelta(days=offset)
            body = await _read(
                client,
                "POST",
                ROUTE,
                headers={"Client-Id": client_id, "Api-Key": api_key},
                json={"day": day.day, "month": day.month, "year": day.year},
            )
            digest.update(hashlib.sha256(body).digest())
            rows = _json(httpx.Response(200, content=body)).get("rows")
            if not isinstance(rows, list) or len(rows) > 10_000:
                raise NativeSourceError("invalid_ozon_realization_rows")
            seen = set()
            try:
                with localcontext() as precision:
                    precision.prec = 64
                    for raw in rows:
                        row = _Row.model_validate(raw)
                        if row.number in seen or not (row.delivered or row.returned):
                            raise NativeSourceError("invalid_ozon_realization_row")
                        seen.add(row.number)
                        net = (row.delivered.quantity if row.delivered else 0) - (
                            row.returned.quantity if row.returned else 0
                        )
                        revenue += row.price * net
                        units += net
            except ValidationError:
                raise NativeSourceError("invalid_ozon_realization_row") from None
    return OzonRealization(snapshot_id=digest.hexdigest(), revenue=revenue, units=units)
