"""Mock восьми выбранных Ozon методов; ответы проходят snapshot из пользовательского Swagger."""

import calendar
import io
import json
import zipfile
from datetime import date, timedelta
from importlib.resources import files
from xml.sax.saxutils import escape

import httpx

from src.integrations.marketplaces.constants import OZON_METHODS
from src.integrations.marketplaces.contracts import validate_ozon
from src.integrations.marketplaces.ozon_realization import ROUTE as REALIZATION_ROUTE


def _mock_xlsx(label: str) -> bytes:
    """Создать валидный транспортный XLSX с demo-меткой; реальная структура отчёта неизвестна."""
    members = {
        "[Content_Types].xml": '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>',
        "_rels/.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="mock_transport" sheetId="1" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',
        "xl/worksheets/sheet1.xml": f'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>{escape(label)}</t></is></c></row></sheetData></worksheet>',
    }
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w") as archive:
        for name, body in members.items():
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, body)
    return target.getvalue()


class OzonFinanceMock:
    """Синтетические финансы: cursor по дням, все номера месяца, два вида отчётов и info."""

    def __init__(
        self,
        window_start: date,
        scenario: str = "normal",
        *,
        api_key="offline-mock-only",
    ):
        if scenario not in {
            "normal",
            "forbidden",
            "rate_limited",
            "repeat_cursor",
            "duplicate_accrual",
            "unknown_type",
            "missing_money",
            "never_ready",
            "failed_report",
            "expired_link",
        }:
            raise ValueError("Неизвестный сценарий Ozon finance")
        self.window_start, self.scenario = window_start, scenario
        self.api_key = api_key
        self.fixture = json.loads(
            files("src.integrations.marketplaces")
            .joinpath("assets/ozon_finance_demo.json")
            .read_text(encoding="utf-8")
        )
        self.calls = []
        self.jobs = {}
        self.report_numbers = set()

    def _response(self, kind, payload):
        validate_ozon(kind, payload, response_status=200)
        return httpx.Response(200, json=payload)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == REALIZATION_ROUTE:
            if (
                request.url.host != "api-seller.ozon.ru"
                or request.headers.get("Api-Key") != self.api_key
            ):
                return httpx.Response(403)
            if self.scenario in {"forbidden", "rate_limited"}:
                return httpx.Response(403 if self.scenario == "forbidden" else 429)
            day = date(**json.loads(request.content))
            offset = (day - self.window_start).days
            self.calls.append(
                ("realization_day", request.url.path, json.loads(request.content))
            )
            rows = {
                0: [
                    {
                        "rowNumber": 1,
                        "seller_price_per_instance": 120,
                        "delivery_commission": {"quantity": 2, "amount": 200},
                    }
                ],
                2: [
                    {
                        "rowNumber": 1,
                        "seller_price_per_instance": 120,
                        "return_commission": {"quantity": 1, "amount": 100},
                    }
                ],
            }
            return httpx.Response(200, json={"rows": rows.get(offset, [])})
        if request.url.host == "ozon-reports.mock.invalid":
            if (
                request.method != "GET"
                or "Api-Key" in request.headers
                or "Client-Id" in request.headers
            ):
                raise ValueError("Скачивание должно быть без API credentials")
            code = request.url.path.removesuffix(".xlsx").lstrip("/")
            if code not in self.jobs:
                return httpx.Response(404)
            if self.scenario == "expired_link":
                return httpx.Response(403)
            self.calls.append(("download", code, None))
            job = self.jobs[code]
            return httpx.Response(
                200,
                content=_mock_xlsx(
                    f"Synthetic transport only: {job['number']} {job['variant']}"
                ),
            )
        kind = next(
            (key for key, path in OZON_METHODS.items() if path == request.url.path),
            None,
        )
        if (
            request.url.host != "api-seller.ozon.ru"
            or request.method != "POST"
            or kind
            not in {
                "accrual_types",
                "accrual_day",
                "accrual_postings",
                "realization_list",
                "realization_create",
                "realization_postings_create",
                "report_info",
            }
        ):
            raise ValueError("Метод не разрешён финансовым mock")
        payload = json.loads(request.content) if request.content else None
        validate_ozon(kind, payload)
        self.calls.append((kind, request.url.path, payload))
        if (
            not request.headers.get("Client-Id")
            or request.headers.get("Api-Key") != self.api_key
        ):
            return httpx.Response(403)
        if self.scenario in {"forbidden", "rate_limited"}:
            return httpx.Response(403 if self.scenario == "forbidden" else 429)
        if kind == "accrual_types":
            return self._response(
                kind, {"accrual_types": self.fixture["accrual_types"]}
            )
        if kind == "accrual_day":
            day = date.fromisoformat(payload["date"])
            rows = []
            for record in self.fixture["accruals"]:
                if self.window_start + timedelta(days=record["day_offset"]) != day:
                    continue
                row = {
                    key: value for key, value in record.items() if key != "day_offset"
                }
                row = json.loads(json.dumps(row))
                row["date"] = day.isoformat()
                row["accrual_id"] = (
                    int(day.strftime("%Y%m%d")) * 10000 + record["accrual_id"]
                )
                if self.scenario == "unknown_type" and row.get("non_item_fee"):
                    row["non_item_fee"]["type_id"] = 999
                if self.scenario == "missing_money":
                    row["total_amount"] = {"currency": "RUB"}
                rows.append(row)
            cursor = payload["last_id"]
            first = cursor == ""
            if cursor not in ("", f"cursor-{day}"):
                raise ValueError("Курсор должен повторять дату")
            selected = rows[:1] if first else rows[1:]
            next_cursor = f"cursor-{day}" if first and len(rows) > 1 else ""
            if self.scenario == "repeat_cursor" and rows:
                next_cursor = f"cursor-{day}"
            if self.scenario == "duplicate_accrual" and not first:
                selected = rows[:1]
            return self._response(kind, {"accruals": selected, "last_id": next_cursor})
        if kind == "accrual_postings":
            return self._response(kind, {"posting_accruals": []})
        if kind == "realization_list":
            start, end = (
                date.fromisoformat(payload["from"]),
                date.fromisoformat(payload["to"]),
            )
            if not 0 <= (end - start).days < 31:
                raise ValueError("Период больше 31 дня")
            last = calendar.monthrange(start.year, start.month)[1]
            reports = [
                {
                    "from": date(start.year, start.month, first).isoformat(),
                    "to": date(start.year, start.month, final).isoformat(),
                    "number": f"DEMO-{start.year}{start.month:02}-{suffix}",
                }
                for first, final, suffix in ((1, 15, "A"), (16, last, "B"))
            ]
            self.report_numbers.update(r["number"] for r in reports)
            return self._response(kind, {"reports": reports})
        if kind in {"realization_create", "realization_postings_create"}:
            if payload["number"] not in self.report_numbers:
                raise ValueError("Номер должен быть получен из списка")
            code = f"mock-finance-{len(self.jobs) + 1}"
            self.jobs[code] = {"number": payload["number"], "variant": kind, "polls": 0}
            return self._response(kind, {"code": code})
        code = payload["code"]
        if code not in self.jobs:
            return httpx.Response(404)
        job = self.jobs[code]
        job["polls"] += 1
        status = (
            "failed"
            if self.scenario == "failed_report"
            else "processing"
            if self.scenario == "never_ready" or job["polls"] == 1
            else "success"
        )
        result = {
            "code": code,
            "status": status,
            "report_type": "FINANCE_REALIZATION_NUMBER_POSTING"
            if job["variant"] == "realization_postings_create"
            else "FINANCE_REALIZATION_NUMBER",
        }
        if status == "success":
            result["file"] = f"https://ozon-reports.mock.invalid/{code}.xlsx"
        if status == "failed":
            result["error"] = "synthetic_failure"
        return self._response(kind, {"result": result})
