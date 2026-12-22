"""Чтение начислений Ozon и демонстрационный протокол выгрузки файлов."""

import base64
import calendar
import hashlib
import io
import json
import zipfile
from datetime import date, timedelta
from urllib.parse import urlsplit

import httpx
from jsonschema.exceptions import ValidationError as SchemaError

from src.integrations.marketplaces.constants import OZON_ACCRUAL_MIN_DATE, OZON_METHODS
from src.integrations.marketplaces.contracts import ozon_snapshot, validate_ozon
from src.integrations.marketplaces.models import (
    OzonAccrualDayRequest,
    OzonPostingAccrualRequest,
    OzonRealizationListRequest,
    OzonReportInfoRequest,
    OzonReportNumberRequest,
    Window,
)
from src.integrations.marketplaces.native import NativeSourceError, _json, _read
from src.integrations.marketplaces.ozon_models import (
    AccrualRecord,
    AccrualType,
    MoneyComponent,
    OzonFinanceSnapshot,
    OzonMoney,
    OzonRawPage,
    OzonReportArtifact,
    RealizationDocument,
)


def _money_components(value, path="", type_id=None, sku=None, quantity=None):
    if isinstance(value, list):
        return [
            component
            for idx, item in enumerate(value)
            for component in _money_components(
                item, f"{path}.{idx}", type_id, sku, quantity
            )
        ]
    if not isinstance(value, dict):
        return []
    type_id = value.get("type_id", type_id)
    sku = value.get("sku", sku)
    quantity = value.get("quantity", quantity)
    if "amount" in value or "currency" in value:
        return [
            MoneyComponent(
                path=path,
                money=OzonMoney.model_validate(value),
                type_id=type_id,
                sku=sku,
                quantity=quantity,
            )
        ]
    return [
        component
        for key, item in value.items()
        for component in _money_components(
            item, f"{path}.{key}" if path else key, type_id, sku, quantity
        )
    ]


class OzonFinanceCollector:
    """Один ограниченный сбор; внешний доступ ограничен чтением начислений."""

    def __init__(
        self,
        client_id: str,
        transport: httpx.MockTransport | None,
        *,
        api_key: str | None = None,
        max_pages_per_day=10,
        max_rows=10000,
        max_reports=20,
        max_polls=5,
        max_total_bytes=4_000_000,
        max_requests=200,
    ):
        if (
            (not api_key and not isinstance(transport, httpx.MockTransport))
            or not client_id
            or not 1 <= max_pages_per_day <= 20
            or not 1 <= max_rows <= 10000
            or not 1 <= max_reports <= 20
            or not 1 <= max_polls <= 20
            or not 1 <= max_requests <= 200
            or not 1 <= max_total_bytes <= 10_000_000
        ):
            raise ValueError("Нужен явный mock и ограниченные бюджеты")
        self.client_id, self.transport = client_id, transport
        self.live = bool(api_key)
        self.api_key = api_key or "offline-mock-only"
        self.max_pages, self.max_rows, self.max_reports, self.max_polls = (
            max_pages_per_day,
            max_rows,
            max_reports,
            max_polls,
        )
        self.max_bytes, self.max_requests = max_total_bytes, max_requests
        self.pages = []
        self.bytes_read = 0
        self.requests = 0
        self.used = False

    def _budget(self, body: bytes):
        self.bytes_read += len(body)
        if self.bytes_read > self.max_bytes:
            raise NativeSourceError("finance_byte_budget")

    def _request_budget(self):
        self.requests += 1
        if self.requests > self.max_requests:
            raise NativeSourceError("finance_request_budget")

    async def _post(self, client, kind, request=None):
        payload = request.model_dump(mode="json") if request is not None else None
        validate_ozon(kind, payload)
        self._request_budget()
        kwargs = {"headers": {"Client-Id": self.client_id, "Api-Key": self.api_key}}
        if payload is not None:
            kwargs["json"] = payload
        content = await _read(
            client, "POST", OZON_METHODS[kind], max_bytes=self.max_bytes, **kwargs
        )
        self._budget(content)
        body = _json(httpx.Response(200, content=content), max_bytes=self.max_bytes)
        try:
            validate_ozon(kind, body, response_status=200)
        except SchemaError:
            raise NativeSourceError("invalid_ozon_finance_contract") from None
        wire_hash = hashlib.sha256(content).hexdigest()
        redacted = (
            kind == "report_info"
            and isinstance(body.get("result"), dict)
            and "file" in body["result"]
        )
        if redacted:
            copy = {
                **body,
                "result": {
                    key: val for key, val in body["result"].items() if key != "file"
                },
            }
            copy["result"]["file"] = "<redacted-download-url>"
            stored = json.dumps(copy, ensure_ascii=False, default=str)
        else:
            stored = content.decode("utf-8-sig")
        self.pages.append(
            OzonRawPage(
                kind=kind,
                request_json=json.dumps(payload, ensure_ascii=False),
                response_json=stored,
                sha256=hashlib.sha256(stored.encode()).hexdigest(),
                wire_sha256=wire_hash,
                download_url_redacted=bool(redacted),
            )
        )
        return body

    async def _download(self, client, url):
        try:
            parsed = urlsplit(url)
            valid = (
                parsed.scheme == "https"
                and parsed.hostname == "ozon-reports.mock.invalid"
                and parsed.port in (None, 443)
                and not parsed.username
                and not parsed.password
                and not parsed.fragment
            )
        except (ValueError, TypeError):
            valid = False
        if not valid:
            raise NativeSourceError("unexpected_finance_download_target")
        self._request_budget()
        response = await client.get(url)
        self._budget(response.content)
        if response.status_code != 200:
            raise NativeSourceError(f"finance_download_http_{response.status_code}")
        try:
            with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                infos = archive.infolist()
                if (
                    len(infos) > 100
                    or sum(i.file_size for i in infos) > self.max_bytes
                    or not {"[Content_Types].xml", "xl/workbook.xml"}
                    <= set(archive.namelist())
                ):
                    raise ValueError("xlsx")
        except (ValueError, zipfile.BadZipFile):
            raise NativeSourceError("invalid_finance_artifact") from None
        return response.content

    async def collect(
        self, window: Window, *, posting_numbers: tuple[str, ...] = ()
    ) -> OzonFinanceSnapshot:
        """Получить каталог, все дневные страницы и все номера/файлы месячных документов.

        Args:
            window: Не более 31 дня; даты источника не пересчитываются в Москву.
            posting_numbers: Необязательные явно известные номера, до 200 для drill-down.

        Returns:
            Scoped mock snapshot с точными Money, компонентами, raw pages и файлами.
            Общие итоги/детализация не суммируются; валюта и отрицательные суммы
            сохранены. Выручка реализации/штуки неизвестны. Source_complete касается
            протокола, не финансовой методики. URL скрыт в сохранённом report_info.
            Нет SQLite/LLM/live; курсоры не переживают отдельный запуск коллектора.

        Raises:
            NativeSourceError: Неполные/противоречивые данные, cursor, ожидание,
                отсутствие обязательных для обработки полей или превышение бюджета.
            ValueError: Неверный период, scope или повторное использование экземпляра.
        """
        if (
            self.used
            or (self.live and posting_numbers)
            or window.start < OZON_ACCRUAL_MIN_DATE
            or not 0 <= (window.end - window.start).days < 31
        ):
            raise ValueError(
                "Нужен новый collector и период 1–31 день начиная с 01.01.2022"
            )
        posting_request = (
            OzonPostingAccrualRequest(posting_numbers=posting_numbers)
            if posting_numbers
            else None
        )
        self.used = True
        records = []
        documents = {}
        artifacts = []
        seen_ids = set()
        async with httpx.AsyncClient(
            base_url="https://api-seller.ozon.ru",
            transport=self.transport,
            follow_redirects=False,
            trust_env=False,
            timeout=20,
        ) as client:
            catalog = await self._post(client, "accrual_types")
            try:
                if not isinstance(catalog["accrual_types"], list):
                    raise ValueError("catalog")
                types = tuple(
                    AccrualType.model_validate(item)
                    for item in catalog["accrual_types"]
                )
                if len(types) > 1000 or len({t.id for t in types}) != len(types):
                    raise ValueError("catalog_ids")
            except (KeyError, ValueError, TypeError):
                raise NativeSourceError("invalid_accrual_catalog") from None
            for offset in range((window.end - window.start).days + 1):
                day = window.start + timedelta(days=offset)
                cursor = ""
                seen_cursors = set()
                for _ in range(self.max_pages):
                    raw = await self._post(
                        client,
                        "accrual_day",
                        OzonAccrualDayRequest.model_validate(
                            {"date": day, "last_id": cursor}
                        ),
                    )
                    try:
                        if not isinstance(raw["accruals"], list) or not isinstance(
                            raw["last_id"], str
                        ):
                            raise ValueError("page")
                        for item in raw["accruals"]:
                            # В Swagger эти поля optional; для безопасной обработки они необходимы.
                            components = _money_components(
                                {
                                    key: value
                                    for key, value in item.items()
                                    if key
                                    not in {
                                        "total_amount",
                                        "date",
                                        "accrual_id",
                                        "accrued_category",
                                        "unit_number",
                                    }
                                }
                            )
                            record = AccrualRecord(
                                accrual_id=item["accrual_id"],
                                source_date=date.fromisoformat(item["date"]),
                                category=item["accrued_category"],
                                unit_number=item.get("unit_number"),
                                total_amount=OzonMoney.model_validate(
                                    item["total_amount"]
                                ),
                                components=tuple(components),
                            )
                            if (
                                record.source_date != day
                                or record.accrual_id in seen_ids
                            ):
                                raise ValueError("duplicate_or_wrong_date")
                            seen_ids.add(record.accrual_id)
                            records.append(record)
                    except (KeyError, ValueError, TypeError):
                        raise NativeSourceError(
                            "invalid_or_conflicting_accrual"
                        ) from None
                    if len(records) > self.max_rows:
                        raise NativeSourceError("finance_row_budget")
                    cursor = raw["last_id"]
                    if not cursor:
                        break
                    if not raw["accruals"] or cursor in seen_cursors:
                        raise NativeSourceError("repeated_or_empty_cursor")
                    seen_cursors.add(cursor)
                else:
                    raise NativeSourceError("incomplete_accrual_pagination")
            if posting_request:
                await self._post(
                    client,
                    "accrual_postings",
                    posting_request,
                )
            # Все месяцы диапазона, не только его крайние даты; общий период <=31 дня.
            months = sorted(
                {
                    (
                        (window.start + timedelta(days=i)).year,
                        (window.start + timedelta(days=i)).month,
                    )
                    for i in range((window.end - window.start).days + 1)
                }
            )
            for year, month in () if self.live else months:
                first, last = (
                    date(year, month, 1),
                    date(year, month, calendar.monthrange(year, month)[1]),
                )
                listing = await self._post(
                    client,
                    "realization_list",
                    OzonRealizationListRequest.model_validate(
                        {"from": first, "to": last}
                    ),
                )
                try:
                    if not isinstance(listing["reports"], list):
                        raise ValueError("reports")
                    for item in listing["reports"]:
                        doc = RealizationDocument(
                            number=item["number"],
                            period=Window(start=item["from"], end=item["to"]),
                        )
                        if doc.period.start < first or doc.period.end > last:
                            raise ValueError("document_period")
                        if doc.number in documents and documents[doc.number] != doc:
                            raise ValueError("conflicting_document")
                        documents[doc.number] = doc
                except (KeyError, ValueError, TypeError):
                    raise NativeSourceError(
                        "invalid_realization_document_list"
                    ) from None
                if len(documents) > self.max_reports:
                    raise NativeSourceError("finance_document_budget")
            for document in documents.values():
                for kind, variant in (
                    ("realization_create", "realization"),
                    ("realization_postings_create", "posting"),
                ):
                    created = await self._post(
                        client, kind, OzonReportNumberRequest(number=document.number)
                    )
                    code = created.get("code")
                    if not isinstance(code, str) or not code or len(code) > 255:
                        raise NativeSourceError("missing_finance_report_code")
                    for _ in range(self.max_polls):
                        info = await self._post(
                            client, "report_info", OzonReportInfoRequest(code=code)
                        )
                        result = info.get("result")
                        if not isinstance(result, dict) or result.get("code") != code:
                            raise NativeSourceError("wrong_finance_report_info")
                        status = result.get("status")
                        expected = (
                            "FINANCE_REALIZATION_NUMBER"
                            if variant == "realization"
                            else "FINANCE_REALIZATION_NUMBER_POSTING"
                        )
                        if result.get("report_type") != expected:
                            raise NativeSourceError("wrong_finance_report_type")
                        if status == "failed":
                            raise NativeSourceError("finance_report_failed")
                        if status in {"waiting", "processing"}:
                            continue
                        if status != "success":
                            raise NativeSourceError("unknown_finance_report_status")
                        content = await self._download(client, result.get("file"))
                        artifacts.append(
                            OzonReportArtifact(
                                document=document,
                                variant=variant,
                                code=code,
                                sha256=hashlib.sha256(content).hexdigest(),
                                content_base64=base64.b64encode(content).decode(),
                            )
                        )
                        break
                    else:
                        raise NativeSourceError("finance_report_not_ready")
        known = {t.id for t in types}
        unknown = tuple(
            sorted(
                {
                    c.type_id
                    for record in records
                    for c in record.components
                    if c.type_id is not None and c.type_id not in known
                }
            )
        )
        schema_hash = ozon_snapshot()["source_sha256"]
        catalog_hash = self.pages[0].sha256
        identity = json.dumps(
            [
                self.client_id,
                self.live,
                window.model_dump(mode="json"),
                schema_hash,
                catalog_hash,
                [p.sha256 for p in self.pages],
                [a.sha256 for a in artifacts],
            ]
        )
        return OzonFinanceSnapshot(
            mode="live" if self.live else "mock",
            client_id=self.client_id,
            window=window,
            snapshot_id=hashlib.sha256(identity.encode()).hexdigest(),
            contract_sha256=schema_hash,
            catalog_version=catalog_hash,
            types=types,
            accruals=tuple(records),
            pages=tuple(self.pages),
            documents=tuple(documents.values()),
            files=tuple(artifacts),
            unknown_type_ids=unknown,
            limitations=(
                "Live читает только каталог и начисления. Закрывающие документы и методика требуют сверки."
                if self.live
                else "Mock-протокол не подтверждает доступ к Ozon или финансовую методику.",
                "Сумма начисления/его детали и seller_price не признаны выручкой до скидок площадки.",
                "Зона дневных дат не сверена с отчётной Москвой; XLSX содержит только транспортную demo-структуру.",
                "Неизвестные type_id сохраняются; валюты не объединяются, пересчёта/FX нет.",
                "Source snapshots, cursor и job state пока не сохраняются в SQLite.",
            ),
        )
