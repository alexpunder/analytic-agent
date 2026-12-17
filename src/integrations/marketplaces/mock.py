"""Native-подобные offline transports. HTTP envelopes ЯМ проверяются официальной схемой."""

import csv
import io
import json
import zipfile
from datetime import timedelta
from importlib.resources import files

import httpx

from src.integrations.marketplaces.contracts import validate_ozon, validate_yandex
from src.integrations.marketplaces.models import (
    OzonAnalyticsRequest,
    YandexShowsRequest,
)


def _fixture(kind):
    return json.loads(
        files("src.integrations.marketplaces")
        .joinpath("assets/native_analytics.json")
        .read_text(encoding="utf-8")
    )[kind]


class OzonAnalyticsMock:
    """/v1/analytics/data: offset/metrics и проверка выбранной схемы предоставленного Swagger."""

    def __init__(self, scenario="normal"):
        if scenario not in {"normal", "forbidden", "rate_limited", "repeat_page"}:
            raise ValueError("Неизвестный сценарий Ozon")
        self.scenario = scenario
        self.calls = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if (
            request.url.host != "api-seller.ozon.ru"
            or request.url.path != "/v1/analytics/data"
            or request.method != "POST"
        ):
            raise ValueError("Метод не разрешён этим mock")
        body = json.loads(request.content)
        validate_ozon("analytics", body)
        query = OzonAnalyticsRequest.model_validate(body)
        if (
            query.metrics != ("ordered_units", "revenue")
            or query.dimension != ("sku", "day")
            or query.date_to < query.date_from
        ):
            raise ValueError("Неподдержанная проекция")
        self.calls.append(body)
        if self.scenario in {"forbidden", "rate_limited"}:
            return httpx.Response(
                403 if self.scenario == "forbidden" else 429,
                json={"code": 7, "message": "mock source unavailable"},
            )
        rows = []
        for item in _fixture("ozon"):
            day = query.date_from + timedelta(days=item["day_offset"])
            if day <= query.date_to:
                rows.append(
                    {
                        "dimensions": [
                            {"id": item["sku"], "name": item["sku"]},
                            {"id": day.isoformat(), "name": day.isoformat()},
                        ],
                        "metrics": [item["ordered_units"], item["ordered_amount_rub"]],
                    }
                )
        offset = 0 if self.scenario == "repeat_page" else query.offset
        totals = [sum(row["metrics"][i] for row in rows) for i in range(2)]
        result = {
            "result": {
                "data": rows[offset : offset + query.limit],
                "totals": totals,
            },
            "timestamp": "2026-12-17T00:00:00Z",
        }
        validate_ozon("analytics", result, response_status=200)
        return httpx.Response(200, json=result)


class YandexReportsMock:
    """Генерация/PROCESSING/DONE и ZIP с проекцией листа; это не полный файл кабинета."""

    def __init__(self, scenario="normal"):
        if scenario not in {
            "normal",
            "forbidden",
            "rate_limited",
            "never_ready",
            "failed",
            "no_data",
            "missing_column",
            "malformed_zip",
            "unexpected_host",
        }:
            raise ValueError("Неизвестный сценарий ЯМ")
        self.scenario = scenario
        self.calls = []
        self.jobs = {}

    def _response(self, kind, body):
        validate_yandex(kind, body, response_status=200)
        return httpx.Response(200, json=body)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.host, request.url.path))
        if (
            request.url.host == "api.partner.market.yandex.ru"
            and request.headers.get("Api-Key") != "offline-mock-only"
        ):
            return httpx.Response(
                401,
                json={
                    "status": "ERROR",
                    "errors": [
                        {"code": "UNAUTHORIZED", "message": "mock token required"}
                    ],
                },
            )
        if request.url.host == "reports.mock.invalid" and "Api-Key" in request.headers:
            raise ValueError("API-ключ не должен уходить в запрос скачивания")
        if (
            request.url.host == "api.partner.market.yandex.ru"
            and request.url.path == "/v2/reports/shows-sales/generate"
            and request.method == "POST"
        ):
            body = json.loads(request.content)
            validate_yandex("shows_sales", body)
            query = YandexShowsRequest.model_validate(body)
            if (
                request.url.params.get("format") != "CSV"
                or query.dateTo < query.dateFrom
            ):
                raise ValueError("Неподдержанный запрос")
            if self.scenario in {"forbidden", "rate_limited"}:
                return httpx.Response(
                    403 if self.scenario == "forbidden" else 420,
                    json={
                        "status": "ERROR",
                        "errors": [
                            {"code": "FORBIDDEN", "message": "mock source unavailable"}
                        ],
                    },
                )
            id = f"mock-report-{len(self.jobs) + 1}"
            self.jobs[id] = [query, 0]
            return self._response(
                "shows_sales",
                {
                    "status": "OK",
                    "result": {"reportId": id, "estimatedGenerationTime": 0},
                },
            )
        if (
            request.url.host == "api.partner.market.yandex.ru"
            and request.url.path.startswith("/v2/reports/info/")
            and request.method == "GET"
        ):
            id = request.url.path.rsplit("/", 1)[-1]
            if id not in self.jobs:
                return httpx.Response(404)
            self.jobs[id][1] += 1
            ready = self.jobs[id][1] > 1
            status = (
                "FAILED"
                if self.scenario == "failed"
                else "PROCESSING"
                if not ready or self.scenario == "never_ready"
                else "DONE"
            )
            result = {"status": status, "generationRequestedAt": "2026-12-17T00:00:00Z"}
            if status == "DONE":
                result["file"] = f"https://reports.mock.invalid/{id}.zip"
                if self.scenario == "unexpected_host":
                    result["file"] = (
                        "https://untrusted.invalid/private?secret=not-for-logs"
                    )
                if self.scenario == "no_data":
                    result["subStatus"] = "NO_DATA"
            return self._response("info", {"status": "OK", "result": result})
        if request.url.host == "reports.mock.invalid" and request.method == "GET":
            id = request.url.path.rsplit("/", 1)[-1].removesuffix(".zip")
            if id not in self.jobs:
                return httpx.Response(404)
            if self.scenario == "malformed_zip":
                return httpx.Response(200, content=b"invalid archive")
            query = self.jobs[id][0]
            text = io.StringIO()
            columns = [
                "DAY",
                "OFFER_ID",
                "ORDER_ITEMS",
                "ORDER_ITEMS_TOTAL_AMOUNT",
                "ORDER_ITEMS_DELIVERED_COUNT",
                "ORDER_ITEMS_RETURNED_COUNT",
                "ORDER_ITEMS_DELIVERED_TOTAL_AMOUNT",
                "ORDER_ITEMS_DELIVERED_FROM_ORDERED_COUNT",
            ]
            if self.scenario == "missing_column":
                columns.remove("ORDER_ITEMS_TOTAL_AMOUNT")
            writer = csv.DictWriter(text, fieldnames=columns, delimiter=";")
            writer.writeheader()
            for item in _fixture("yandex"):
                day = query.dateFrom + timedelta(days=item["day_offset"])
                if day > query.dateTo:
                    continue
                row = dict(
                    zip(
                        [
                            "DAY",
                            "OFFER_ID",
                            "ORDER_ITEMS",
                            "ORDER_ITEMS_TOTAL_AMOUNT",
                            "ORDER_ITEMS_DELIVERED_COUNT",
                            "ORDER_ITEMS_RETURNED_COUNT",
                            "ORDER_ITEMS_DELIVERED_TOTAL_AMOUNT",
                            "ORDER_ITEMS_DELIVERED_FROM_ORDERED_COUNT",
                        ],
                        [
                            day.isoformat(),
                            item["sku"],
                            item["ordered_units"],
                            item["ordered_amount_rub"],
                            item["delivered_units"],
                            item["returned_units"],
                            item["delivered_amount_rub"],
                            item["delivered_from_ordered_units"],
                        ],
                        strict=True,
                    )
                )
                writer.writerow({key: row[key] for key in columns})
            archive = io.BytesIO()
            with zipfile.ZipFile(
                archive, "w", compression=zipfile.ZIP_DEFLATED
            ) as target:
                target.writestr(
                    "sales_funnel_report.csv", text.getvalue().encode("utf-8")
                )
            return httpx.Response(
                200,
                content=archive.getvalue(),
                headers={"Content-Type": "application/zip"},
            )
        raise ValueError("Метод не разрешён этим mock")
