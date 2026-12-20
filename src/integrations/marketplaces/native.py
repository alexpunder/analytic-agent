"""Ограниченные collectors только с MockTransport. Live и финансовая нормализация не включены."""

import csv
import hashlib
import io
import json
import zipfile
from datetime import date
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

import httpx
from jsonschema.exceptions import ValidationError as SchemaError

from src.integrations.marketplaces.constants import NATIVE_SOURCE_VERSION
from src.integrations.marketplaces.contracts import validate_ozon, validate_yandex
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


def _result(marketplace, window, rows, count, scope_id):
    content = "\n".join(row.model_dump_json() for row in rows)
    digest = hashlib.sha256(
        json.dumps(
            [
                NATIVE_SOURCE_VERSION,
                marketplace,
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
        limitations=(
            "Mock transport; полученный результат ещё не сохраняется как источник полного отчёта.",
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
    request = OzonAnalyticsRequest(
        date_from=window.start, date_to=window.end, limit=page_size
    )
    rows = []
    seen = set()
    async with httpx.AsyncClient(
        base_url="https://api-seller.ozon.ru",
        transport=transport,
        follow_redirects=False,
    ) as client:
        for page in range(max_pages):
            body = request.model_dump(mode="json") | {"offset": len(rows)}
            raw = _json(
                await client.post(
                    "/v1/analytics/data",
                    json=body,
                    headers={"Client-Id": client_id, "Api-Key": "offline-mock-only"},
                )
            )
            try:
                data = raw["result"]["data"]
                validate_ozon("analytics", raw, response_status=200)
                if not isinstance(data, list) or len(data) > page_size:
                    raise ValueError("rows")
                for item in data:
                    dims, metrics = item["dimensions"], item["metrics"]
                    if len(dims) != 2 or len(metrics) != 2:
                        raise ValueError("dimensions_or_metrics")
                    if type(metrics[0]) not in (int, Decimal) or type(
                        metrics[1]
                    ) not in (int, Decimal):
                        raise ValueError("native_metrics_must_be_numbers")
                    sku, day = dims[0]["id"], date.fromisoformat(dims[1]["id"])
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
                return _result("ozon", window, rows, page + 1, client_id)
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
            day = date.fromisoformat(raw["DAY"])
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
    request = YandexShowsRequest(
        campaignId=campaign_id, dateFrom=window.start, dateTo=window.end
    )
    payload = request.model_dump(mode="json")
    validate_yandex("shows_sales", payload)
    async with httpx.AsyncClient(
        base_url="https://api.partner.market.yandex.ru",
        transport=transport,
        follow_redirects=False,
    ) as client:
        body = _json(
            await client.post(
                "/v2/reports/shows-sales/generate",
                params={"format": "CSV"},
                json=payload,
                headers={"Api-Key": "offline-mock-only"},
            ),
            max_bytes=max_bytes,
        )
        try:
            validate_yandex("shows_sales", body, response_status=200)
            if body["status"] != "OK":
                raise ValueError("api_error")
            report_id = body["result"]["reportId"]
            if (
                not isinstance(report_id, str)
                or not report_id
                or any(
                    c
                    not in "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ-_"
                    for c in report_id
                )
            ):
                raise ValueError("report_id")
        except (SchemaError, KeyError, TypeError, ValueError):
            raise NativeSourceError("invalid_generation_response") from None
        for poll in range(max_polls):
            body = _json(
                await client.get(
                    f"/v2/reports/info/{report_id}",
                    headers={"Api-Key": "offline-mock-only"},
                ),
                max_bytes=max_bytes,
            )
            try:
                validate_yandex("info", body, response_status=200)
                if body["status"] != "OK":
                    raise ValueError("api_error")
                result = body["result"]
                status = result["status"]
            except (SchemaError, KeyError, TypeError, ValueError):
                raise NativeSourceError("invalid_report_info") from None
            if status == "FAILED" or result.get("subStatus") == "NO_DATA":
                raise NativeSourceError("report_unavailable")
            if status != "DONE":
                continue
            url = result.get("file", "")
            parsed = urlsplit(url)
            if (
                parsed.scheme != "https"
                or parsed.hostname != "reports.mock.invalid"
                or parsed.username
                or parsed.password
                or parsed.port not in (None, 443)
            ):
                raise NativeSourceError("unexpected_download_target")
            response = await client.get(url)
            if response.status_code != 200:
                raise NativeSourceError(f"download_http_{response.status_code}")
            rows = read_sales_csv_archive(
                response.content, window, max_bytes=max_bytes, max_rows=max_rows
            )
            return _result("yandex", window, rows, poll + 3, campaign_id)
    raise NativeSourceError("report_not_ready")
