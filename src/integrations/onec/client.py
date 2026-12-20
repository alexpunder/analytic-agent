"""Один HTTP-контекст, ограниченные ответы и точный разбор REST без повторов."""

import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx
from pydantic import ValidationError

from src.integrations.onec.config import OneCSettings
from src.integrations.onec.mock import OneCMock
from src.integrations.onec.models import MetadataPage, OneCRequest, QueryResponse
from src.integrations.onec.templates import TEMPLATES

ERRORS = {
    "disabled": "Интеграция 1С выключена",
    "live_profile": "Live-профиль 1С не подтверждён: нужны права чтения, выключенные команды, JSON и очистка журналов",
    "timeout": "Истёк бюджет ожидания 1С; выполнение в базе могло продолжиться",
    "transport": "Сетевая ошибка 1С; автоматический повтор не выполнялся",
    "access": "Нет доступа к операции 1С",
    "http": "Источник 1С вернул ошибку HTTP",
    "source": "Источник 1С сообщил об ошибке выполнения",
    "contract": "Ответ 1С не соответствует выбранному JSON-контракту",
    "bytes": "Превышен бюджет размера ответа 1С",
    "pagination": "Пагинация метаданных неполна или противоречива",
    "rows": "Превышен бюджет строк 1С",
    "busy": "Уже выполняется загрузка 1С; дождитесь её завершения",
}


class OneCError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(ERRORS[code])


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
    проверки профиля ONEC-003. Ошибка не содержит исходное тело или пути базы.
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


def decode_body(body: str | bytes) -> dict:
    """Разобрать JSON-объект и проверить признак успеха прямого REST."""
    result = decode_json_object(body)
    if type(result.get("success")) is not bool:
        raise OneCError("contract")
    if not result["success"]:
        raise OneCError("source")
    return result


@dataclass
class OneCPage:
    body: str
    rows: list[dict[str, Any]]
    has_more: bool = False
    next_offset: int = 0
    partial_reason: str | None = None
    total_count: int | None = None


class OneCClient:
    """Только выбранные REST-маршруты; клиент не кешируется между event loop."""

    def __init__(
        self,
        settings: OneCSettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.settings, self.transport = settings, transport
        self.http = None
        self.bytes_received = 0

    async def __aenter__(self):
        s = self.settings
        if not s.enabled:
            raise OneCError("disabled")
        if s.mode == "live" and (
            not s.live_profile_confirmed
            or not s.access_token.get_secret_value().strip()
            or s.database_id.strip() in {"", "synthetic", "default"}
        ):
            raise OneCError("live_profile")
        self.bytes_received = 0
        transport = (
            httpx.MockTransport(OneCMock(s.mock_scenario))
            if s.mode == "mock" and self.transport is None
            else self.transport
        )
        self.http = httpx.AsyncClient(
            base_url=(
                "http://onec.mock.invalid/" if s.mode == "mock" else s.base_url + "/"
            ),
            transport=transport,
            headers={
                "Authorization": "Bearer "
                + (
                    s.access_token.get_secret_value()
                    if s.mode == "live"
                    else "mock-only"
                ),
                "Accept": "application/json",
            },
            timeout=s.timeout_seconds,
            trust_env=False,
            follow_redirects=False,
        )
        return self

    async def __aexit__(self, *_):
        if self.http:
            await self.http.aclose()
            self.http = None

    async def fetch(self, query: OneCRequest, *, offset: int = 0) -> OneCPage:
        """Получить одну проверенную страницу, сохранив байты до нормализации.

        Args:
            query: Метаданные либо ID известного технического шаблона, без raw SQL.
            offset: Смещение только списка метаданных, вычисленное сервисом.

        Returns:
            Исходный JSON и ограниченные строки. У query запрашивается L+1:
            лишняя строка означает partial, без выдуманной query-пагинации.
            Детали метаданных всегда partial до проверки секций/типов профилем.
            Никаких повторов после сетевой ошибки или таймаута; уже отправленная
            операция может продолжать работу в 1С. Ошибки source/HTTP безопасны.
        """
        if self.http is None:
            raise RuntimeError("Используйте OneCClient через async with")
        s = self.settings
        if query.kind == "query":
            path = "api/execute_query"
            payload = {
                "query": TEMPLATES[query.template_id],
                "params": {},
                "limit": s.page_size + 1,
                "include_schema": True,
            }
        else:
            path = "api/get_metadata"
            payload = {"limit": s.page_size, "offset": offset}
            if query.kind == "metadata_detail":
                payload.update(filter=query.filter, sections=["properties"])
            else:
                payload["meta_type"] = query.meta_type
                if query.name_mask:
                    payload["name_mask"] = query.name_mask
        chunks, size = [], 0
        try:
            async with self.http.stream("POST", path, json=payload) as response:
                if response.status_code in {401, 403}:
                    raise OneCError("access")
                if response.status_code != 200:
                    raise OneCError("http")
                if (
                    response.headers.get("content-type", "")
                    .split(";", 1)[0]
                    .strip()
                    .lower()
                    != "application/json"
                ):
                    raise OneCError("contract")
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    self.bytes_received += len(chunk)
                    if (
                        size > s.max_response_bytes
                        or self.bytes_received > s.max_total_bytes
                    ):
                        raise OneCError("bytes")
                    chunks.append(chunk)
        except httpx.TimeoutException:
            raise OneCError("timeout") from None
        except httpx.HTTPError:
            raise OneCError("transport") from None
        raw = b"".join(chunks)
        data = decode_body(raw)
        try:
            body = raw.decode("utf-8")
            if query.kind == "query":
                parsed = QueryResponse.model_validate(data)
                names = {c.name for c in parsed.schema_.columns}
                expected = (
                    {"Probe"}
                    if query.template_id == "connection_probe_v1"
                    else {"Amount", "LargeAmount"}
                )
                if len(parsed.data) > s.page_size + 1 or any(
                    set(row) != names for row in parsed.data
                ):
                    raise OneCError("contract")
                if (
                    names != expected
                    or any(
                        set(c.types) - {"Число", "Number"}
                        for c in parsed.schema_.columns
                    )
                    or any(
                        type(value) is not int and not isinstance(value, Decimal)
                        for row in parsed.data
                        for value in row.values()
                    )
                ):
                    raise OneCError("contract")
                return OneCPage(
                    body,
                    parsed.data[: s.page_size],
                    partial_reason="query_limit_reached"
                    if len(parsed.data) > s.page_size
                    else None,
                )
            if query.kind == "metadata_detail":
                if not isinstance(data.get("data"), dict):
                    raise OneCError("contract")
                return OneCPage(
                    body,
                    [data["data"]],
                    partial_reason="metadata_details_profile_unverified",
                )
            page = MetadataPage.model_validate(data)
            if (
                page.offset != offset
                or page.limit != s.page_size
                or page.returned != len(page.data)
                or page.returned > page.limit
                or page.next_offset != offset + page.returned
                or page.next_offset > page.count
                or page.has_more != (page.next_offset < page.count)
                or page.truncated != page.has_more
                or (page.has_more and page.returned == 0)
                or any(
                    not row.ПолноеИмя.startswith(query.meta_type + ".")
                    for row in page.data
                )
            ):
                raise OneCError("pagination")
            return OneCPage(
                body,
                [row.model_dump() for row in page.data],
                page.has_more,
                page.next_offset,
                total_count=page.count,
            )
        except (ValidationError, UnicodeError):
            raise OneCError("contract") from None
