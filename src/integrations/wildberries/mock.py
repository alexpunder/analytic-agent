"""Изолированный HTTP mock: проверяет запросы, фильтры, курсоры и ответы WB."""

import json
from datetime import datetime
from typing import Any

import httpx

from src.integrations.wildberries.contracts import ASSETS, contracts, validate


def timestamp(value: str) -> datetime:
    from datetime import UTC, timedelta, timezone

    result = datetime.fromisoformat(value)
    return (
        result.replace(tzinfo=timezone(timedelta(hours=3)))
        if result.tzinfo is None
        else result.astimezone(UTC)
    )


class WBMock:
    def __init__(self, scenario: str = "normal"):
        self.scenario = scenario
        self.calls = 0
        self.fixtures = json.loads((ASSETS / "demo.json").read_text(encoding="utf-8"))

    def _error(
        self, spec: dict, status: int, headers: dict | None = None
    ) -> httpx.Response:
        payload = {
            "title": "Демонстрационная ошибка WB",
            "detail": self.scenario,
            "code": "mock",
            "requestId": f"mock-{self.calls}",
            "origin": "mock",
            "status": status,
            "statusText": "Mock error",
            "timestamp": "2026-12-09T00:00:00Z",
        }
        schema = spec["responses"][str(status)]["content"]["application/problem+json"][
            "schema"
        ]
        validate(schema, payload)
        return httpx.Response(
            status,
            headers={"Content-Type": "application/problem+json", **(headers or {})},
            json=payload,
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        matches = []
        for kind, spec in contracts()["endpoints"].items():
            path = spec["path"]
            if kind == "report_details":
                path = path.replace("{reportId}", request.url.path.rsplit("/", 1)[-1])
            if (
                request.url.host == spec["host"]
                and request.url.path == path
                and request.method == spec["method"]
            ):
                matches.append((kind, spec))
        if len(matches) != 1:
            raise ValueError("Mock WB получил неизвестный HTTP-запрос")
        if request.headers.get("Authorization") != "mock-only":
            raise ValueError("Mock WB принимает только локальный mock-only токен")
        kind, spec = matches[0]
        if request.method == "POST":
            params = json.loads(request.content)
            validate(spec["request"], params)
            if set(params) - set(spec["request"].get("properties", {})):
                raise ValueError("Неизвестный параметр WB")
        else:
            params = dict(request.url.params)
            if "flag" in params:
                params["flag"] = int(params["flag"])
            validate(spec["request"], params)
        if self.scenario == "forbidden":
            return self._error(spec, 403)
        if self.scenario == "rate_limit_once" and self.calls == 1:
            return self._error(spec, 429, {"Retry-After": "0"})
        if self.scenario == "partial" and self.calls > 1:
            raise httpx.ReadTimeout("Mock: прерванная загрузка", request=request)
        fixture_kind = "finance" if kind == "report_details" else kind
        rows: list[dict[str, Any]] = (
            [] if self.scenario == "empty" else self.fixtures["datasets"][fixture_kind]
        )
        if kind in ("orders", "sales"):
            if params.get("flag", 0) != 0:
                raise ValueError("Mock поддерживает используемый адаптером flag=0")
            cursor = timestamp(params["dateFrom"])
            rows = [row for row in rows if timestamp(row["lastChangeDate"]) > cursor]
            rows = sorted(rows, key=lambda row: timestamp(row["lastChangeDate"]))[:2]
        else:
            if kind == "report_details":
                report_id = int(request.url.path.rsplit("/", 1)[-1])
                rows = [row for row in rows if row["reportId"] == report_id]
            else:
                start, end = params["dateFrom"][:10], params["dateTo"][:10]
                rows = [
                    row
                    for row in rows
                    if row["dateFrom"] <= end and row["dateTo"] >= start
                ]
            # В наборе только недельные отчёты, дневной запрос не выдаёт их повторно.
            if params.get("period", "weekly") == "daily":
                rows = []
            if kind == "reports":
                offset = params.get("offset", 0)
                rows = rows[offset : offset + min(params.get("limit", 1000), 2)]
            else:
                rows = [row for row in rows if row["rrdId"] > params.get("rrdId", 0)]
                rows = sorted(rows, key=lambda row: row["rrdId"])[
                    : min(params.get("limit", 100000), 2)
                ]
            if not rows:
                return httpx.Response(204)
        validate(spec["response"], rows)
        return httpx.Response(200, json=rows)
