"""Недельная проекция официальных месячных листов реализации Яндекс Маркета."""

import asyncio
import csv
import hashlib
import io
import zipfile
from calendar import monthrange
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, localcontext
from time import monotonic

import httpx

from src.integrations.marketplaces.models import (
    Contract,
    Exact,
    Window,
    YandexMonthlyRequest,
)
from src.integrations.marketplaces.native import NativeSourceError, request_yandex_csv

YANDEX_FINANCIAL_VERSION = "yandex-realization-sheets-v2"
MAX_REALIZATION_BYTES = 8_000_000
SELLER_COLUMNS = (
    "PRICE_WITH_VAT_AND_NO_DISCOUNT",
    "SHOP_MARKETPLACE_DISCOUNT",
    "SPASIBO_DISCOUNT",
    "YANDEX_PLUS_DISCOUNT",
)
SHEETS = (
    (
        "delivered.csv",
        "DELIVERY_DATE",
        "DELIVERED_COUNT",
        "DELIVERED_PRICE_SUM_WITH_VAT_AND_DISCOUNTS",
        1,
    ),
    (
        "returned.csv",
        "RETURN_WAREHOUSE_OR_SC_ACCEPT_DATE",
        "RETURNED_COUNT",
        "RETURN_PRICE_SUM_WITH_VAT_AND_DISCOUNTS",
        -1,
    ),
)


class YandexRealization(Contract):
    """Доставки минус выданные возвраты в двух денежных базах."""

    snapshot_id: str
    units: int
    amount_after_all_discounts: Exact
    amount_at_seller_prices: Exact | None = None


def _seller_amount(row, units: int, paid: Decimal) -> Decimal | None:
    try:
        original, *discounts = (Decimal(row[column]) for column in SELLER_COLUMNS)
    except (InvalidOperation, TypeError):
        return None
    if any(not value.is_finite() or value < 0 for value in (original, *discounts)):
        return None
    seller = (original - sum(discounts, Decimal(0))) * units
    return seller if seller >= paid else None


def _read_month(
    content: bytes, window: Window, month: date
) -> tuple[int, Decimal, Decimal | None]:
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            infos = archive.infolist()
            if (
                len(infos) > 20
                or len({i.filename for i in infos}) != len(infos)
                or sum(i.file_size for i in infos) > MAX_REALIZATION_BYTES
            ):
                raise ValueError("archive_budget")
            net_units = 0
            amount = Decimal(0)
            seller_amount = Decimal(0)
            seller_complete = True
            for name, date_col, count_col, sum_col, sign in SHEETS:
                sheet = archive.read(name).decode("utf-8-sig")
                header = sheet.partition("\n")[0]
                delimiter = ";" if ";" in header else ","
                reader = csv.DictReader(io.StringIO(sheet), delimiter=delimiter)
                required = {"ORDER_ID", "YOUR_SKU", date_col, count_col, sum_col}
                if not required <= set(reader.fieldnames or ()):
                    raise ValueError("missing_columns")
                seller_complete &= set(SELLER_COLUMNS) <= set(reader.fieldnames or ())
                seen = set()
                for index, row in enumerate(reader):
                    if index >= 50000:
                        raise ValueError("sheet_row_budget")
                    day_text = row[date_col]
                    day = (
                        datetime.strptime(day_text, "%d.%m.%Y").date()
                        if "." in day_text
                        else date.fromisoformat(day_text)
                    )
                    if not window.start <= day <= window.end:
                        continue
                    if (day.year, day.month) != (month.year, month.month):
                        raise ValueError("event_reported_in_another_month")
                    units, total = int(row[count_col]), Decimal(row[sum_col])
                    identity = (row["ORDER_ID"], row["YOUR_SKU"], day, units, total)
                    if (
                        not all(identity[:2])
                        or identity in seen
                        or units <= 0
                        or not total.is_finite()
                        or total < 0
                    ):
                        raise ValueError("invalid_or_duplicate_realization_row")
                    seen.add(identity)
                    net_units += sign * units
                    amount += sign * total
                    if seller_complete:
                        reference = _seller_amount(row, units, total)
                        if reference is None:
                            seller_complete = False
                        else:
                            seller_amount += sign * reference
        return net_units, amount, seller_amount if seller_complete else None
    except (
        ValueError,
        KeyError,
        zipfile.BadZipFile,
        csv.Error,
        TypeError,
        InvalidOperation,
        RuntimeError,
    ):
        raise NativeSourceError("invalid_yandex_realization_archive") from None


async def collect_yandex_realization(
    window: Window,
    *,
    as_of: date,
    business_id: int,
    campaign_id: int,
    api_key: str,
    download_host: str,
    transport: httpx.MockTransport | None = None,
    mock: bool = False,
) -> YandexRealization:
    """Получить обе месячные части, отфильтровать даты событий и свернуть без PII."""
    if not business_id or not api_key or (mock and transport is None):
        raise NativeSourceError("yandex_configuration")
    months = sorted({window.start.replace(day=1), window.end.replace(day=1)})
    if (window.end - window.start).days != 6:
        raise NativeSourceError("expected_yandex_week")
    if not mock and any(
        month.replace(day=monthrange(month.year, month.month)[1]) >= as_of
        for month in months
    ):
        raise NativeSourceError("yandex_realization_waiting_closed_month")
    hashes = hashlib.sha256(
        f"{YANDEX_FINANCIAL_VERSION}/{business_id}/{campaign_id}/{window}".encode()
    )
    net_units = 0
    amount = Decimal(0)
    seller_amount: Decimal | None = Decimal(0)
    previous_request = None
    for month in months:
        if not mock and previous_request is not None:
            await asyncio.sleep(max(0, 120 - (monotonic() - previous_request)))
        previous_request = monotonic()
        request = YandexMonthlyRequest(
            campaignId=campaign_id, year=month.year, month=month.month
        )
        content, _ = await request_yandex_csv(
            "realization",
            request.model_dump(mode="json"),
            business_id=business_id,
            api_key=api_key,
            mode="mock" if mock else "live",
            download_host=download_host,
            transport=transport,
            max_polls=3,
            max_bytes=MAX_REALIZATION_BYTES,
        )
        hashes.update(hashlib.sha256(content).digest())
        with localcontext() as precision:
            precision.prec = 64
            units, money, seller = _read_month(content, window, month)
            net_units += units
            amount += money
            seller_amount = (
                seller_amount + seller
                if seller_amount is not None and seller is not None
                else None
            )
    return YandexRealization(
        snapshot_id=hashes.hexdigest(),
        units=net_units,
        amount_after_all_discounts=amount,
        amount_at_seller_prices=seller_amount,
    )
