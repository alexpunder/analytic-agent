"""Ограниченное чтение оперативных отчётов Ozon и Яндекс Маркета."""

import asyncio
import csv
import hashlib
import io
import json
import zipfile
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Literal
from urllib.parse import urlsplit

import httpx
from jsonschema.exceptions import ValidationError as SchemaError

from src.integrations.marketplaces.constants import NATIVE_SOURCE_VERSION
from src.integrations.marketplaces.contracts import (
    validate_ozon,
    validate_yandex,
    yandex_contracts,
)
from src.integrations.marketplaces.models import (
    NativeAnalytics,
    NativeRow,
    OzonAnalyticsRequest,
    Window,
    YandexShowsRequest,
)


class NativeSourceError(ValueError):
    """Безопасный код ошибки без тела ответа, токена и подписанного URL."""


def _json(response: httpx.Response, *, max_bytes: int = 1_000_000) -> dict:
    if response.status_code != 200:
        raise NativeSourceError(f"source_http_{response.status_code}")
    if len(response.content) > max_bytes:
        raise NativeSourceError("response_byte_budget")
    try:
        body = json.loads(response.content, parse_float=Decimal)
    except (ValueError, UnicodeError):
        raise NativeSourceError("invalid_json") from None
    if not isinstance(body, dict):
        raise NativeSourceError("invalid_response_shape")
    return body


async def _read(client, method, url, *, max_bytes=1_000_000, **kwargs):
    """Применить бюджет к декодируемому телу до его сохранения в памяти."""
    try:
        async with client.stream(method, url, **kwargs) as response:
            if response.status_code != 200:
                raise NativeSourceError(f"source_http_{response.status_code}")
            content = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                if len(content) + len(chunk) > max_bytes:
                    raise NativeSourceError("response_byte_budget")
                content.extend(chunk)
            return bytes(content)
    except httpx.HTTPError:
        raise NativeSourceError("marketplace_transport") from None


async def _request_json(client, method, url, *, max_bytes=1_000_000, **kwargs):
    content = await _read(client, method, url, max_bytes=max_bytes, **kwargs)
    return _json(httpx.Response(200, content=content), max_bytes=max_bytes)


def _result(marketplace, window, rows, count, scope_id, *, mode="mock"):
    content = "\n".join(row.model_dump_json() for row in rows)
    digest = hashlib.sha256(
        json.dumps(
            [
                NATIVE_SOURCE_VERSION,
                marketplace,
                mode,
                scope_id,
                window.model_dump(mode="json"),
                content,
            ]
        ).encode()
    ).hexdigest()
    return NativeAnalytics(
        marketplace=marketplace,
        window=window,
        rows=tuple(rows),
        response_count=count,
        scope_id=str(scope_id),
        snapshot_id=digest,
        mode=mode,
        limitations=(
            "Синтетический HTTP-транспорт."
            if mode == "mock"
            else "Данные кабинета требуют контрольной бизнес-сверки.",
            "Это оперативные заказы/доставки, не финансовая реализация до скидок площадки и не выплата.",
            "Финансовая нормализация/временные зоны/подписка/права требуют отдельной проверки.",
            "Валюта RUB задана синтетическим профилем; валюту кабинета до live нужно подтвердить.",
            "Строки отчёта проверяются по документированной проекции, не по полной OpenAPI-схеме файла.",
        ),
    )


async def collect_mock_ozon_analytics(
    window: Window,
    *,
    client_id: str,
    transport: httpx.MockTransport,
    page_size: int = 1000,
    max_pages: int = 20,
    max_rows: int = 10000,
) -> NativeAnalytics:
    """Пройти offset-пагинацию native-подобного Ozon без реального HTTP.

    Args:
        window: Календарные границы источника; соответствие Москве не предполагается.
        client_id: Синтетический Client-Id для изоляции mock-кабинета.
        transport: Обязательный MockTransport; обычный/неявный live запрещён.
        page_size: 1…1000; metrics/dimensions фиксированы и читаются по позиции.
        max_pages: Максимум запросов; достижение лимита не означает полноту.
        max_rows: Максимум строк; при превышении нет усечённого успешного результата.

    Returns:
        NativeAnalytics с точной суммой заказов, но null реализации/выручки компании.
        Нет ключей API, дискового store или вызова модели. Серверные totals не
        складываются со строками. Проверяется выбранная схема предоставленного
        Swagger; collector поддерживает только фиксированную аналитическую проекцию.
    """
    if (
        not isinstance(transport, httpx.MockTransport)
        or not client_id
        or not 1 <= max_pages <= 100
        or not 1 <= max_rows <= 10000
    ):
        raise ValueError("Нужен явный mock и ограниченный бюджет")
    return await collect_ozon_analytics(
        window,
        client_id=client_id,
        api_key="offline-mock-only",
        mode="mock",
        transport=transport,
        page_size=page_size,
        max_pages=max_pages,
        max_rows=max_rows,
        daily_totals=False,
    )


async def collect_ozon_analytics(
    window: Window,
    *,
    client_id: str,
    api_key: str,
    mode: Literal["mock", "live"],
    transport: httpx.MockTransport | None = None,
    page_size: int = 1000,
    max_pages: int = 20,
    max_rows: int = 10000,
    daily_totals: bool = True,
) -> NativeAnalytics:
    """Читать только аналитический метод, по дням или по SKU в mock-профиле.

    Live использует один запрос агрегатов по дням. Группировка по SKU
    требует отдельного регламента пагинации и ограничений площадки.
    """
    if not client_id or not api_key or (mode == "mock" and transport is None):
        raise ValueError("Нужен настроенный кабинет и ключ либо mock-транспорт")
    if mode == "live" and not daily_totals:
        raise ValueError("Для live используется ограниченная проекция по дням")
    request = OzonAnalyticsRequest(
        date_from=window.start,
        date_to=window.end,
        limit=page_size,
        dimension=("day",) if daily_totals else ("sku", "day"),
    )
    rows = []
    seen = set()
    async with httpx.AsyncClient(
        base_url="https://api-seller.ozon.ru",
        transport=transport,
        follow_redirects=False,
        trust_env=False,
        timeout=20,
    ) as client:
        for page in range(1 if daily_totals else max_pages):
            body = request.model_dump(mode="json") | {"offset": len(rows)}
            raw = await _request_json(
                client,
                "POST",
                "/v1/analytics/data",
                json=body,
                headers={"Client-Id": client_id, "Api-Key": api_key},
            )
            try:
                data = raw["result"]["data"]
                validate_ozon("analytics", raw, response_status=200)
                if not isinstance(data, list) or len(data) > page_size:
                    raise ValueError("rows")
                for item in data:
                    dims, metrics = item["dimensions"], item["metrics"]
                    if len(dims) != len(request.dimension) or len(metrics) != 2:
                        raise ValueError("dimensions_or_metrics")
                    if type(metrics[0]) not in (int, Decimal) or type(
                        metrics[1]
                    ) not in (int, Decimal):
                        raise ValueError("native_metrics_must_be_numbers")
                    sku = "daily-total" if daily_totals else dims[0]["id"]
                    day = date.fromisoformat(dims[-1]["id"])
                    units = Decimal(str(metrics[0]))
                    if (
                        isinstance(metrics[0], bool)
                        or not units.is_finite()
                        or units != units.to_integral_value()
                        or units < 0
                        or units > 2**63 - 1
                    ):
                        raise ValueError("units")
                    row = NativeRow(
                        sku=sku,
                        day=day,
                        ordered_units=int(units),
                        ordered_amount_rub=metrics[1],
                    )
                    if not window.start <= day <= window.end or (sku, day) in seen:
                        raise ValueError("duplicate_or_outside_period")
                    seen.add((sku, day))
                    rows.append(row)
            except (KeyError, TypeError, ValueError, InvalidOperation, SchemaError):
                raise NativeSourceError("invalid_ozon_analytics_projection") from None
            if len(rows) > max_rows:
                raise NativeSourceError("row_budget")
            if len(data) < page_size:
                return _result("ozon", window, rows, page + 1, client_id, mode=mode)
    raise NativeSourceError("incomplete_pagination")


def read_sales_csv_archive(
    content: bytes, window: Window, *, max_bytes: int = 1_000_000, max_rows: int = 10000
) -> tuple[NativeRow, ...]:
    """Прочитать нужный лист ZIP в памяти с лимитами и без извлечения файлов на диск.

    Поддержана проекция sales_funnel_report.csv. Дополнительные колонки допускаются,
    пропуск критических/неизвестный формат — ошибка. Файл остаётся недоверенным:
    нет eval, переходов по ссылкам, исполнения формул или угадывания денежных единиц.
    """
    if len(content) > max_bytes:
        raise NativeSourceError("archive_byte_budget")
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            infos = archive.infolist()
            if (
                not infos
                or len(infos) > 20
                or sum(i.file_size for i in infos) > max_bytes
                or len({i.filename for i in infos}) != len(infos)
            ):
                raise ValueError("archive_budget_or_duplicates")
            if any(i.file_size > max(1, i.compress_size) * 100 for i in infos):
                raise ValueError("compression_ratio")
            text = archive.read("sales_funnel_report.csv").decode("utf-8-sig")
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=";,")
        reader = csv.DictReader(io.StringIO(text), dialect=dialect)
        columns = {
            "DAY",
            "OFFER_ID",
            "ORDER_ITEMS",
            "ORDER_ITEMS_TOTAL_AMOUNT",
            "ORDER_ITEMS_DELIVERED_COUNT",
            "ORDER_ITEMS_RETURNED_COUNT",
            "ORDER_ITEMS_DELIVERED_TOTAL_AMOUNT",
        }
        if not columns <= set(reader.fieldnames or ()):
            raise ValueError("missing_columns")
        rows = []
        seen = set()
        for raw in reader:
            raw_day = raw["DAY"]
            day = (
                datetime.strptime(raw_day, "%d.%m.%Y").date()
                if "." in raw_day
                else date.fromisoformat(raw_day)
            )
            row = NativeRow(
                sku=raw["OFFER_ID"],
                day=day,
                ordered_units=int(raw["ORDER_ITEMS"]),
                ordered_amount_rub=raw["ORDER_ITEMS_TOTAL_AMOUNT"],
                delivered_units=int(raw["ORDER_ITEMS_DELIVERED_COUNT"]),
                returned_units=int(raw["ORDER_ITEMS_RETURNED_COUNT"]),
                delivered_amount_rub=raw["ORDER_ITEMS_DELIVERED_TOTAL_AMOUNT"],
            )
            if not window.start <= day <= window.end or (row.sku, day) in seen:
                raise ValueError("duplicate_or_outside_period")
            seen.add((row.sku, day))
            rows.append(row)
            if len(rows) > max_rows:
                raise ValueError("row_budget")
        return tuple(rows)
    except (
        ValueError,
        TypeError,
        KeyError,
        UnicodeError,
        zipfile.BadZipFile,
        csv.Error,
        RuntimeError,
    ):
        raise NativeSourceError("invalid_or_unsupported_sales_archive") from None


async def collect_mock_yandex_analytics(
    window: Window,
    *,
    campaign_id: int,
    transport: httpx.MockTransport,
    max_polls: int = 5,
    max_bytes: int = 1_000_000,
    max_rows: int = 10000,
) -> NativeAnalytics:
    """Пройти генерацию → ограниченный polling → CSV ZIP на mock-транспорте ЯМ.

    Args:
        window: Включительные календарные даты запроса, не месячная реализация.
        campaign_id: Один явно выбранный синтетический магазин, не весь бизнес.
        transport: MockTransport; реальная сеть и ключи этим интерфейсом запрещены.
        max_polls: Не более 100 проверок info; PROCESSING не означает готовность.
        max_bytes: Лимит ответа и распакованных данных.
        max_rows: Лимит строк, без успешного усечения.

    Returns:
        NativeAnalytics с оперативными полями; когортные колонки не используются
        как доставленные за неделю. Финансовая выручка/реализация остаются null.
        В mock нет реального ожидания; live нужны регламент частоты и сохранение job ID.
    """
    if (
        not isinstance(transport, httpx.MockTransport)
        or not 1 <= max_polls <= 100
        or not 1 <= max_rows <= 10000
    ):
        raise ValueError("Нужен явный mock и ограниченный polling")
    return await collect_yandex_analytics(
        window,
        campaign_id=campaign_id,
        business_id=None,
        api_key="offline-mock-only",
        mode="mock",
        transport=transport,
        max_polls=max_polls,
        max_bytes=max_bytes,
        max_rows=max_rows,
        download_host="reports.mock.invalid",
    )


async def collect_yandex_analytics(
    window: Window,
    *,
    campaign_id: int,
    business_id: int | None,
    api_key: str,
    mode: Literal["mock", "live"],
    download_host: str,
    transport: httpx.MockTransport | None = None,
    max_polls: int = 5,
    max_bytes: int = 4_000_000,
    max_rows: int = 10000,
) -> NativeAnalytics:
    """Запросить один отчёт магазина, проверить статус и скачать ограниченный ZIP.

    Live использует POST reports/info v3. Скачивание допускается только
    с явно заданного HTTPS-хоста, без API-ключа и перенаправлений.
    """
    if (
        not api_key
        or (mode == "mock" and transport is None)
        or (mode == "live" and not business_id)
    ):
        raise ValueError("Нужен настроенный кабинет и ключ либо mock-транспорт")
    request = YandexShowsRequest(
        campaignId=campaign_id,
        businessId=business_id,
        dateFrom=window.start,
        dateTo=window.end,
    )
    payload = request.model_dump(mode="json", exclude_none=True)
    content, count = await request_yandex_csv(
        "shows_sales",
        payload,
        business_id=business_id,
        api_key=api_key,
        mode=mode,
        download_host=download_host,
        transport=transport,
        max_polls=max_polls,
        max_bytes=max_bytes,
    )
    rows = read_sales_csv_archive(
        content, window, max_bytes=max_bytes, max_rows=max_rows
    )
    return _result("yandex", window, rows, count, campaign_id, mode=mode)


async def request_yandex_csv(
    kind: Literal["shows_sales", "realization"],
    payload: dict,
    *,
    business_id: int | None,
    api_key: str,
    mode: Literal["mock", "live"],
    download_host: str,
    transport: httpx.MockTransport | None,
    max_polls: int = 5,
    max_bytes: int = 4_000_000,
) -> tuple[bytes, int]:
    """Генерация и скачивание одного из поддержанных CSV-отчётов."""
    validate_yandex(kind, payload)
    headers = {"Api-Key": api_key}
    async with httpx.AsyncClient(
        base_url="https://api.partner.market.yandex.ru",
        transport=transport,
        follow_redirects=False,
        trust_env=False,
        timeout=20,
    ) as client:
        body = await _request_json(
            client,
            "POST",
            yandex_contracts()[kind]["path"],
            params={"format": "CSV"},
            json=payload,
            headers=headers,
            max_bytes=max_bytes,
        )
        try:
            validate_yandex(kind, body, response_status=200)
            if body["status"] != "OK":
                raise ValueError("api_error")
            report_id = body["result"]["reportId"]
            if (
                not isinstance(report_id, str)
                or not report_id
                or len(report_id) > 255
                or any(
                    c
                    not in "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ-_"
                    for c in report_id
                )
            ):
                raise ValueError("report_id")
        except (SchemaError, KeyError, TypeError, ValueError):
            raise NativeSourceError("invalid_generation_response") from None
        estimate = body["result"].get("estimatedGenerationTime", 0)
        if mode == "live" and type(estimate) is int and estimate > 0:
            await asyncio.sleep(min(estimate, 90))
        for poll in range(max_polls):
            if business_id is None:
                body = await _request_json(
                    client,
                    "GET",
                    f"/v2/reports/info/{report_id}",
                    headers=headers,
                    max_bytes=max_bytes,
                )
            else:
                body = await _request_json(
                    client,
                    "POST",
                    f"/v3/businesses/{business_id}/reports/info",
                    headers=headers,
                    json={"reportIds": [report_id]},
                    max_bytes=max_bytes,
                )
            try:
                if body["status"] != "OK":
                    raise ValueError("api_error")
                if business_id is None:
                    validate_yandex("info", body, response_status=200)
                    result = body["result"]
                else:
                    reports = body["result"]["reports"]
                    if len(reports) != 1 or reports[0]["reportId"] != report_id:
                        raise ValueError("unexpected_report_id")
                    result = reports[0]["report"]
                status = result["status"]
                if status not in {"PENDING", "PROCESSING", "FAILED", "DONE"}:
                    raise ValueError("unexpected_report_status")
            except (SchemaError, KeyError, TypeError, ValueError):
                raise NativeSourceError("invalid_report_info") from None
            if status == "FAILED" or result.get("subStatus") == "NO_DATA":
                raise NativeSourceError("report_unavailable")
            if status != "DONE":
                if mode == "live" and poll + 1 < max_polls:
                    await asyncio.sleep(10)
                continue
            url = result.get("file", "")
            try:
                parsed = urlsplit(url)
                allowed_url = (
                    parsed.scheme == "https"
                    and parsed.hostname == download_host
                    and parsed.username is None
                    and parsed.password is None
                    and parsed.port in (None, 443)
                    and not parsed.fragment
                )
            except (TypeError, ValueError, AttributeError):
                allowed_url = False
            if not allowed_url:
                raise NativeSourceError("unexpected_download_target")
            return await _read(client, "GET", url, max_bytes=max_bytes), poll + 3
    raise NativeSourceError("report_not_ready")
