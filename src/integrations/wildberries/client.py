"""Выбранные операции DeviceIngineering/wb-mcp-server (MIT), адаптированные.

Источник и лицензия: THIRD_PARTY_NOTICES.md. Только чтение, один HTTP-клиент
на async-контекст. Пагинация и точный разбор JSON добавлены в нашем адаптере.
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from src.integrations.wildberries.config import WBSettings
from src.integrations.wildberries.contracts import endpoint, validate, validate_response
from src.integrations.wildberries.mock import WBMock, timestamp
from src.integrations.wildberries.models import WBRequest


class WBError(RuntimeError):
    """Сообщение без токенов, HTTP-тел и URL с чувствительными параметрами."""


@dataclass
class WBPage:
    body: str
    rows: list[dict[str, Any]]


def _decode(kind: str, content: bytes) -> list[dict[str, Any]]:
    rows = json.loads(content, parse_float=Decimal)
    validate_response(kind, rows)
    return rows


class WBClient:
    def __init__(self, settings: WBSettings):
        self.settings = settings
        self.http: httpx.AsyncClient | None = None
        self.next_request: dict[str, float] = {}

    async def __aenter__(self) -> "WBClient":
        if (
            self.settings.mode == "live"
            and not self.settings.api_token.get_secret_value()
        ):
            raise WBError("Для live нужен WB_API_TOKEN")
        transport = (
            httpx.MockTransport(WBMock(self.settings.mock_scenario))
            if self.settings.mode == "mock"
            else None
        )
        token = (
            self.settings.api_token.get_secret_value()
            if self.settings.mode == "live"
            else "mock-only"
        )
        self.http = httpx.AsyncClient(
            headers={"Authorization": token},
            transport=transport,
            timeout=self.settings.timeout_seconds,
            follow_redirects=False,
            trust_env=False,
        )
        return self

    async def __aexit__(self, *_: Any) -> None:
        if self.http is not None:
            await self.http.aclose()
            self.http = None

    def _interval(self, kind: str) -> float:
        if self.settings.mode == "mock":
            return 0
        if self.settings.token_type == "base":
            return 43200 if kind == "finance" else 10800
        return 60

    async def _wait(self, seconds: float) -> None:
        if seconds > self.settings.max_wait_seconds:
            raise WBError(
                "Ожидание лимита WB превышает WB_MAX_WAIT_SECONDS; загрузка не завершена"
            )
        if seconds > 0:
            await asyncio.sleep(seconds)

    async def _request(
        self, kind: str, params: dict, report_id: int | None = None
    ) -> httpx.Response:
        if self.http is None:
            raise WBError("WBClient должен использоваться внутри async with")
        spec = endpoint(kind)
        validate(spec["request"], params)
        if (
            self.settings.mode == "live"
            and self.settings.token_type == "base"
            and kind in ("reports", "report_details")
        ):
            raise WBError(
                "Этот метод требует другого типа токена; используйте детализацию за период"
            )
        path = spec["path"].replace("{reportId}", str(report_id))
        # Один бюджет на хост: конкурентные WB-загрузки сериализует сервис.
        bucket = spec["host"]
        for attempt in range(self.settings.max_retries + 1):
            await self._wait(
                max(0, self.next_request.get(bucket, 0) - time.monotonic())
            )
            self.next_request[bucket] = time.monotonic() + self._interval(kind)
            try:
                response = await self.http.request(
                    spec["method"],
                    f"https://{spec['host']}{path}",
                    **(
                        {"json": params}
                        if spec["method"] == "POST"
                        else {"params": params}
                    ),
                )
            except httpx.TransportError:
                if attempt == self.settings.max_retries:
                    raise WBError(
                        "Сетевая ошибка или таймаут WB; загрузка не завершена"
                    ) from None
                await self._wait(2**attempt)
                continue
            if (
                response.status_code in (429, 500, 502, 503, 504)
                and attempt < self.settings.max_retries
            ):
                retry = response.headers.get("Retry-After") or response.headers.get(
                    "X-Ratelimit-Retry"
                )
                try:
                    delay = float(retry) if retry else 2**attempt
                except ValueError:
                    try:
                        delay = (
                            parsedate_to_datetime(retry) - datetime.now(UTC)
                        ).total_seconds()
                    except (TypeError, ValueError, OverflowError):
                        delay = 2**attempt
                await self._wait(max(0, delay))
                continue
            if response.status_code not in (200, 204):
                raise WBError(
                    f"WB вернул HTTP {response.status_code}; данные не считаются полными"
                )
            return response
        raise WBError("Исчерпаны попытки WB")

    # Формирование запросов адаптировано из одноимённых методов исходного клиента.
    async def finance_sales_reports_list(
        self,
        date_from: str,
        date_to: str,
        period: str = "weekly",
        limit: int = 1000,
        offset: int = 0,
    ) -> httpx.Response:
        return await self._request(
            "reports",
            {
                "dateFrom": date_from,
                "dateTo": date_to,
                "period": period,
                "limit": limit,
                "offset": offset,
            },
        )

    async def finance_sales_report_detailed(
        self,
        date_from: str,
        date_to: str,
        limit: int = 100000,
        rrd_id: int = 0,
        period: str = "weekly",
    ) -> httpx.Response:
        return await self._request(
            "finance",
            {
                "dateFrom": date_from,
                "dateTo": date_to,
                "limit": limit,
                "rrdId": rrd_id,
                "period": period,
            },
        )

    async def finance_sales_report_by_id(
        self, report_id: int, limit: int = 100000, rrd_id: int = 0
    ) -> httpx.Response:
        return await self._request(
            "report_details", {"limit": limit, "rrdId": rrd_id}, report_id
        )

    async def stats_orders(self, date_from: str, flag: int = 0) -> httpx.Response:
        return await self._request("orders", {"dateFrom": date_from, "flag": flag})

    async def stats_sales(self, date_from: str, flag: int = 0) -> httpx.Response:
        return await self._request("sales", {"dateFrom": date_from, "flag": flag})

    async def pages(self, query: WBRequest) -> AsyncIterator[WBPage]:
        if query.kind == "report_details" and query.report_id is None:
            raise WBError("Для детализации отчёта нужен report_id")
        cursor: int | str = (
            (
                datetime.combine(query.start, datetime.min.time())
                - timedelta(microseconds=1)
            ).isoformat()
            if query.kind in ("orders", "sales")
            else 0
        )
        start, end = query.start.isoformat(), query.end.isoformat()
        for _ in range(self.settings.max_pages):
            if query.kind == "finance":
                response = await self.finance_sales_report_detailed(
                    start, end, self.settings.page_size, int(cursor), query.period
                )
            elif query.kind == "report_details":
                response = await self.finance_sales_report_by_id(
                    query.report_id, self.settings.page_size, int(cursor)
                )
            elif query.kind == "reports":
                response = await self.finance_sales_reports_list(
                    start,
                    end,
                    query.period,
                    min(self.settings.page_size, 1000),
                    int(cursor),
                )
            elif query.kind == "orders":
                response = await self.stats_orders(str(cursor))
            else:
                response = await self.stats_sales(str(cursor))
            if response.status_code == 204:
                if query.kind in ("orders", "sales"):
                    raise WBError("Неожиданный HTTP 204 в оперативной статистике WB")
                return
            if (
                response.headers.get("Content-Type", "").split(";")[0].strip()
                != "application/json"
            ):
                raise WBError("WB вернул неожиданный Content-Type")
            try:
                rows = await asyncio.to_thread(_decode, query.kind, response.content)
            except (ValueError, TypeError) as error:
                raise WBError("Ответ WB не соответствует JSON-контракту") from error
            if not rows:
                if query.kind in ("orders", "sales", "reports"):
                    return
                raise WBError("Детализация WB вернула [] вместо ожидаемого 204")
            if query.kind in ("finance", "report_details"):
                next_cursor = rows[-1]["rrdId"]
                if next_cursor <= cursor or any(row["rrdId"] <= cursor for row in rows):
                    raise WBError("Курсор финансовой детализации WB не продвигается")
            elif query.kind == "reports":
                next_cursor = int(cursor) + len(rows)
            else:
                next_cursor = rows[-1]["lastChangeDate"]
                if timestamp(next_cursor) <= timestamp(str(cursor)):
                    raise WBError("Курсор оперативной статистики WB не продвигается")
            yield WBPage(response.text, rows)
            cursor = next_cursor
        raise WBError("Достигнут WB_MAX_PAGES; результат частичный")
