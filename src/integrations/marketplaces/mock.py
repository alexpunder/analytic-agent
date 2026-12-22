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
    YandexMonthlyRequest,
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
            or query.dimension not in (("sku", "day"), ("day",))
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
        if query.dimension == ("day",):
            daily = {}
            for row in rows:
                day = row["dimensions"][1]
                point = daily.setdefault(
                    day["id"], {"dimensions": [day], "metrics": [0, 0]}
                )
                for index, value in enumerate(row["metrics"]):
                    point["metrics"][index] += value
            rows = list(daily.values())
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

    def __init__(self, scenario="normal", *, api_key="offline-mock-only"):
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
        self.api_key = api_key
        self.calls = []
        self.jobs = {}

    def _response(self, kind, body):
        validate_yandex(kind, body, response_status=200)
        return httpx.Response(200, json=body)

    def _info(self, id):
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
                result["file"] = "https://untrusted.invalid/private?secret=not-for-logs"
            if self.scenario == "no_data":
                result["subStatus"] = "NO_DATA"
        return result

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.host, request.url.path))
        if (
            request.url.host == "api.partner.market.yandex.ru"
            and request.headers.get("Api-Key") != self.api_key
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
        if (
            request.url.host == "api.partner.market.yandex.ru"
            and request.url.path == "/v2/reports/goods-realization/generate"
            and request.method == "POST"
        ):
            body = json.loads(request.content)
            validate_yandex("realization", body)
            query = YandexMonthlyRequest.model_validate(body)
            if request.url.params.get("format") != "CSV":
                raise ValueError("Неподдержанный формат")
            id = f"mock-realization-{len(self.jobs) + 1}"
            self.jobs[id] = [query, 0]
            return self._response(
                "realization",
                {
                    "status": "OK",
                    "result": {"reportId": id, "estimatedGenerationTime": 0},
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
            and request.url.path.startswith("/v3/businesses/")
            and request.url.path.endswith("/reports/info")
            and request.method == "POST"
        ):
            payload = json.loads(request.content)
            (id,) = payload["reportIds"]
            if id not in self.jobs:
                return httpx.Response(404)
            query = self.jobs[id][0]
            business_id = (
                query.businessId if isinstance(query, YandexShowsRequest) else 200
            )
            if request.url.path != f"/v3/businesses/{business_id}/reports/info":
                raise ValueError("Отчёт вне mock-кабинета")
            return httpx.Response(
                200,
                json={
                    "status": "OK",
                    "result": {"reports": [{"reportId": id, "report": self._info(id)}]},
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
            return self._response("info", {"status": "OK", "result": self._info(id)})
        if request.url.host == "reports.mock.invalid" and request.method == "GET":
            id = request.url.path.rsplit("/", 1)[-1].removesuffix(".zip")
            if id not in self.jobs:
                return httpx.Response(404)
            if self.scenario == "malformed_zip":
                return httpx.Response(200, content=b"invalid archive")
            query = self.jobs[id][0]
            if isinstance(query, YandexMonthlyRequest):
                return httpx.Response(200, content=_realization_archive(query))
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


def _realization_archive(query: YandexMonthlyRequest) -> bytes:
    """Синтетические проекции листов реализации с событиями по обе стороны границы месяца."""
    plots = (
        (
            "delivered.csv",
            "DELIVERY_DATE",
            "DELIVERED_COUNT",
            "DELIVERED_PRICE_SUM_WITH_VAT_AND_DISCOUNTS",
            (
                (
                    "2026-11-29",
                    "901",
                    "sample-outside",
                    4,
                    "2400.00",
                    "640",
                    "0",
                    "0",
                    "0",
                ),
                ("2026-11-30", "910", "ym-001", 2, "610.00", "350", "20", "0", "5"),
                ("2026-12-01", "911", "ym-002", 1, "390.00", "440", "10", "0", "0"),
            ),
        ),
        (
            "returned.csv",
            "RETURN_WAREHOUSE_OR_SC_ACCEPT_DATE",
            "RETURNED_COUNT",
            "RETURN_PRICE_SUM_WITH_VAT_AND_DISCOUNTS",
            (("2026-12-02", "910", "ym-001", 1, "305.00", "350", "20", "0", "5"),),
        ),
    )
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as target:
        for name, date_col, count_col, sum_col, rows in plots:
            page = io.StringIO()
            writer = csv.writer(page, delimiter=";")
            writer.writerow(
                (
                    date_col,
                    "ORDER_ID",
                    "YOUR_SKU",
                    count_col,
                    sum_col,
                    "PRICE_WITH_VAT_AND_NO_DISCOUNT",
                    "SHOP_MARKETPLACE_DISCOUNT",
                    "SPASIBO_DISCOUNT",
                    "YANDEX_PLUS_DISCOUNT",
                )
            )
            month = f"{query.year:04d}-{query.month:02d}"
            writer.writerows(row for row in rows if row[0][:7] == month)
            target.writestr(name, page.getvalue().encode("utf-8"))
    return archive.getvalue()
