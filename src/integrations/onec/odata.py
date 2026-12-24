"""Ограниченный OData-пилот чтения заголовков чеков реальной УНФ."""

import re
import ssl
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from functools import partial
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlencode, urlsplit, urlunsplit
from uuid import UUID

import httpx
from pydantic import (
    AliasChoices,
    Field,
    SecretStr,
    StrictBool,
    ValidationError,
    field_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from src.analytics.wb_weekly import MOSCOW
from src.core.config import PROJECT_ROOT
from src.integrations.onec.client import OneCError, decode_json_object
from src.reports.owners.base import Contract, Exact

ODATA_TOOL = "get_onec_odata_receipt_probe"
ODATA_WEEK_TOOL = "get_onec_odata_week_pilot"
LIVE_ODATA_TOOLS = {ODATA_TOOL, ODATA_WEEK_TOOL}
MAX_DOCUMENTS = 500
MAX_BYTES = 512 * 1024
RECEIPTS = ("Document_ЧекККМ", "Document_ЧекККМВозврат")
SALES_REGISTER = "AccumulationRegister_Продажи_RecordType"
SALES_REGISTER_FIELDS = (
    "Recorder",
    "Recorder_Type",
    "Period",
    "Active",
    "LineNumber",
    "Количество",
    "Сумма",
)
CURRENCY_RESOURCE = re.compile(
    r"Catalog_Валюты\(guid'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'\)"
)
DATA_FIELDS = (
    "Ref_Key",
    "Date",
    "Posted",
    "DeletionMark",
    "СуммаДокумента",
    "ВалютаДокумента_Key",
)
WEEK_HEADER_FIELDS = (*DATA_FIELDS, "СтруктурнаяЕдиница_Key")
ARCHIVE_SALE_FIELDS = (*WEEK_HEADER_FIELDS, "Статус", "ЧекНеОплаченПослеПробития")
SHIPMENT_RESOURCE = "Document_РасходнаяНакладная"
SHIPMENT_FIELDS = (*DATA_FIELDS, "Организация_Key", "Контрагент_Key", "ВидОперации")
ASSEMBLY_RESOURCE = "Document_СборкаЗапасов"
ASSEMBLY_FIELDS = (
    "Ref_Key",
    "Date",
    "Posted",
    "DeletionMark",
    "ВидОперации",
    "ЗаказНаПроизводство_Key",
)
ASSEMBLY_PRODUCTS = ASSEMBLY_RESOURCE + "_Продукция"
ASSEMBLY_PRODUCT_FIELDS = (
    "Ref_Key",
    "LineNumber",
    "Номенклатура_Key",
    "Количество",
    "ЕдиницаИзмерения",
    "ЕдиницаИзмерения_Type",
)
ASSEMBLY_ITEM_FIELDS = ("Ref_Key", "Parent_Key", "ЕдиницаИзмерения_Key", "Description")
LINE_FIELDS = (
    "Ref_Key",
    "LineNumber",
    "Номенклатура_Key",
    "Количество",
    "Сумма",
    "Всего",
    "СтруктурнаяЕдиница_Key",
)
PRODUCT_LINE_FIELDS = (*LINE_FIELDS, "ЕдиницаИзмерения", "ЕдиницаИзмерения_Type")
BARCODE_RESOURCE = "Catalog_ШтрихкодыУпаковокТоваров"
BARCODE_FIELDS = (
    "ЗначениеШтрихкода",
    "Номенклатура_Key",
    "Характеристика_Key",
    "DeletionMark",
)
PRODUCT_CATALOG_FIELDS = (
    "Ref_Key",
    "Артикул",
    "Description",
    "Parent_Key",
    "ТипНоменклатуры",
    "ЕдиницаИзмерения_Key",
)
ITEM_RESOURCE = "Catalog_Номенклатура"
STORE_RESOURCE = "Catalog_СтруктурныеЕдиницы"
TIME_RESOURCE = "AccumulationRegister_Табель_RecordType"
STAFF_RESOURCE = "Catalog_Сотрудники"
TIME_PROJECTIONS = {
    TIME_RESOURCE: (
        "Period",
        "Active",
        "СтруктурнаяЕдиница_Key",
        "Сотрудник_Key",
        "Часов",
    ),
    STAFF_RESOURCE: ("Ref_Key", "Description"),
    STORE_RESOURCE: ("Ref_Key", "Description"),
}
WEEK_CATALOG_FIELDS = {
    ITEM_RESOURCE: ("Ref_Key", "ТипНоменклатуры"),
    STORE_RESOURCE: ("Ref_Key", "ТипСтруктурнойЕдиницы", "Description"),
}
DEMAND_LINE_FIELDS = (
    *LINE_FIELDS,
    "Характеристика_Key",
    "ЕдиницаИзмерения",
    "ЕдиницаИзмерения_Type",
    "НоменклатураНабора_Key",
)
DEMAND_ITEM_FIELDS = (
    *WEEK_CATALOG_FIELDS[ITEM_RESOURCE],
    "Description",
    "КатегорияНоменклатуры_Key",
    "ЕдиницаИзмерения_Key",
    "ИспользоватьНаборыЕдиницИзмерения",
)
DEMAND_UNIT_RESOURCE = "Catalog_КлассификаторЕдиницИзмерения"
DEMAND_UNIT_FIELDS = ("Ref_Key", "Code", "Description")
DEMAND_REGISTER_FIELDS = (
    *SALES_REGISTER_FIELDS,
    "Номенклатура_Key",
    "Характеристика_Key",
)


class ODataSettings(BaseSettings):
    """Выделенные параметры пилота и совместимость с локальным файлом доступа."""

    model_config = SettingsConfigDict(
        env_prefix="ONEC_ODATA_",
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )
    enabled: bool = False
    pilot_day: date | None = None
    pilot_week_start: date | None = None
    archive_2025: bool = False
    report_from: date | None = None
    report_through: date | None = None
    shipments_profile_path: Path | None = None
    production_profile_path: Path | None = None
    web_url: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("ONEC_ODATA_WEB_URL", "LINK_1C"),
    )
    username: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("ONEC_ODATA_USERNAME", "LOGIN_1C"),
    )
    password: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices(
            "ONEC_ODATA_PASSWORD", "PASSWORD_1C", "PASSORD_1C"
        ),
    )

    @field_validator("report_from", "report_through", mode="before")
    @classmethod
    def optional_report_date(cls, value):
        return None if value == "" else value

    def uses_archive(self, start: date, end: date) -> bool:
        """Архив УНФ за 2025 год применяется только в разрешённых рабочих отчётах."""
        return (
            self.archive_2025
            and start.year <= 2025 <= end.year
            and self.permits_report(start, end)
        )

    def permits_report(self, start: date, end: date) -> bool:
        """Разрешить ограниченный период или прежнюю явно выбранную ISO-неделю."""
        if (
            not self.enabled
            or end >= datetime.now(MOSCOW).date()
            or not 0 <= (end - start).days < 366
        ):
            return False
        legacy = start == self.pilot_week_start and end == start + timedelta(days=6)
        return legacy or bool(
            self.report_from
            and self.report_from <= start <= end
            and (self.report_through is None or end <= self.report_through)
        )

    def endpoint(self) -> str:
        """Получить OData-адрес той же HTTPS-публикации без учётных данных."""
        try:
            parts = urlsplit(self.web_url.get_secret_value().strip())
            valid = (
                parts.scheme == "https"
                and parts.hostname
                and parts.username is None
                and not (parts.query or parts.fragment)
            )
            _ = parts.port
        except ValueError:
            valid = False
        if not valid:
            raise ODataIssue("configuration")
        path = re.split(
            r"/(?:e1cib/|ru_ru/|webclient/|index\.html|odata/standard\.odata(?:/|$))",
            parts.path,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0].rstrip("/")
        return urlunsplit(
            (parts.scheme, parts.netloc, path + "/odata/standard.odata", "", "")
        )


class ODataIssue(ValueError):
    """Безопасный код проблемы, без URL, заголовков и тела ответа."""

    def __init__(self, code: str, http_status: int | None = None):
        super().__init__(code)
        self.code = code
        self.http_status = http_status


class _Receipt(Contract):
    reference: UUID = Field(validation_alias="Ref_Key")
    timestamp: datetime = Field(validation_alias="Date")
    posted: StrictBool = Field(validation_alias="Posted")
    deleted: StrictBool = Field(validation_alias="DeletionMark")
    document_amount: Exact = Field(validation_alias="СуммаДокумента", ge=0)
    currency_key: UUID = Field(validation_alias="ВалютаДокумента_Key")


class ReceiptRead(Contract):
    status: Literal["complete", "partial", "unavailable"]
    documents: int | None = None
    document_amount_sum: Decimal | None = None
    issue: str | None = None
    http_status: int | None = None


class ODataReceiptProbe(Contract):
    """Агрегаты видимых учётной записи документов, без идентификаторов и строк."""

    kind: Literal["onec_odata_receipt_probe"] = "onec_odata_receipt_probe"
    mode: Literal["live"] = "live"
    business_verified: Literal[False] = False
    day: date
    status: Literal["complete", "partial", "unavailable"]
    sales: ReceiptRead
    returns: ReceiptRead
    currency: Literal["RUB"] | None = None
    issue: str | None = None


async def require_read_only(
    request: httpx.Request,
    *,
    base: httpx.URL,
    weekly: bool = False,
    register: bool = False,
    demand_history: bool = False,
    shipments: bool = False,
    assemblies: bool = False,
    timesheet: bool = False,
    products: bool = False,
) -> None:
    """Запретить любые операции вне читаемых ресурсов пилота до отправки."""
    url = request.url
    prefix = f"{base.path.rstrip('/')}/"
    resource = url.path.removeprefix(prefix) if url.path.startswith(prefix) else ""
    projections = dict.fromkeys(RECEIPTS, DATA_FIELDS)
    if timesheet:
        projections.update(TIME_PROJECTIONS)
    if shipments:
        projections[SHIPMENT_RESOURCE] = SHIPMENT_FIELDS
    if assemblies:
        projections[ASSEMBLY_RESOURCE] = ASSEMBLY_FIELDS
    if weekly:
        projections.update(dict.fromkeys(RECEIPTS, WEEK_HEADER_FIELDS))
        projections.update({entity + "_Запасы": LINE_FIELDS for entity in RECEIPTS})
        projections.update(WEEK_CATALOG_FIELDS)
        if register:
            projections[SALES_REGISTER] = SALES_REGISTER_FIELDS
        if demand_history:
            projections.update(
                {entity + "_Запасы": DEMAND_LINE_FIELDS for entity in RECEIPTS}
            )
            projections[ITEM_RESOURCE] = DEMAND_ITEM_FIELDS
            projections[DEMAND_UNIT_RESOURCE] = DEMAND_UNIT_FIELDS
            if register:
                projections[SALES_REGISTER] = DEMAND_REGISTER_FIELDS
    if assemblies:
        projections[ASSEMBLY_PRODUCTS] = ASSEMBLY_PRODUCT_FIELDS
        projections[ITEM_RESOURCE] = ASSEMBLY_ITEM_FIELDS
        projections[DEMAND_UNIT_RESOURCE] = DEMAND_UNIT_FIELDS
    if products:
        projections.update(
            {entity + "_Запасы": PRODUCT_LINE_FIELDS for entity in RECEIPTS}
        )
        projections[SHIPMENT_RESOURCE + "_Запасы"] = PRODUCT_LINE_FIELDS
        projections[ITEM_RESOURCE] = PRODUCT_CATALOG_FIELDS
        projections[BARCODE_RESOURCE] = BARCODE_FIELDS
        projections[DEMAND_UNIT_RESOURCE] = DEMAND_UNIT_FIELDS
    fields = (
        ("Code",)
        if CURRENCY_RESOURCE.fullmatch(resource)
        else projections.get(resource)
    )
    if (
        weekly
        and resource == RECEIPTS[0]
        and url.params.get("$select") == ",".join(ARCHIVE_SALE_FIELDS)
    ):
        fields = ARCHIVE_SALE_FIELDS
    options = {"$format", "$select", "$filter", "$top"}
    if (weekly or shipments or assemblies or timesheet) and resource in projections:
        options.add("$inlinecount")
    try:
        body = request.content
    except httpx.RequestNotRead:
        raise ODataIssue("read_only") from None
    if (
        request.method != "GET"
        or body
        or (url.scheme, url.host, url.port) != (base.scheme, base.host, base.port)
        or any(
            name in request.headers
            for name in ("X-HTTP-Method", "X-HTTP-Method-Override", "X-Method-Override")
        )
        or fields is None
        or url.params.get_list("$select") != [",".join(fields)]
        or set(url.params) - options
        or any(len(url.params.get_list(name)) != 1 for name in url.params)
    ):
        raise ODataIssue("read_only")


def open_odata_client(
    settings: ODataSettings,
    base: str,
    transport: httpx.AsyncBaseTransport | None,
    *,
    weekly: bool = False,
    register: bool = False,
    demand_history: bool = False,
    shipments: bool = False,
    assemblies: bool = False,
    timesheet: bool = False,
    products: bool = False,
) -> httpx.AsyncClient:
    """Создать клиент чтения для одного ограниченного запуска."""
    username = settings.username.get_secret_value()
    password = settings.password.get_secret_value()
    if not username.strip() or not password:
        raise ODataIssue("configuration")
    guard = partial(
        require_read_only,
        base=httpx.URL(base),
        weekly=weekly,
        register=register,
        demand_history=demand_history,
        shipments=shipments,
        assemblies=assemblies,
        timesheet=timesheet,
        products=products,
    )
    return httpx.AsyncClient(
        auth=httpx.BasicAuth(username, password),
        follow_redirects=False,
        trust_env=False,
        verify=ssl.create_default_context(),
        timeout=12,
        transport=transport,
        event_hooks={"request": [guard]},
    )


async def _read_json(
    client: httpx.AsyncClient, base: str, path: str, params: dict
) -> dict:
    # 1С на проверенной публикации возвращает 500 для фильтров с пробелами как "+".
    resource = quote(path, safe="()'")
    query = urlencode(params, quote_via=quote, safe="$")
    url = f"{base}/{resource}?{query}"
    try:
        async with client.stream(
            "GET", url, headers={"Accept": "application/json"}
        ) as response:
            if response.status_code != 200:
                raise ODataIssue("http_error", response.status_code)
            if "json" not in response.headers.get("content-type", "").casefold():
                raise ODataIssue("unexpected_format")
            body = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=8192):
                if len(body) + len(chunk) > MAX_BYTES:
                    raise ODataIssue("byte_limit")
                body.extend(chunk)
    except httpx.HTTPError:
        raise ODataIssue("transport") from None
    try:
        return decode_json_object(bytes(body))
    except OneCError:
        raise ODataIssue("unexpected_format") from None


async def _read_receipts(
    client, base, entity, day
) -> tuple[ReceiptRead, tuple[_Receipt, ...]]:
    params = {
        "$format": "json",
        "$select": ",".join(DATA_FIELDS),
        "$filter": receipt_day_filter(day),
        "$top": MAX_DOCUMENTS + 1,
    }
    try:
        data = await _read_json(client, base, entity, params)
        raw = data.get("value")
        if not isinstance(raw, list):
            raise ODataIssue("unexpected_format")
        next_page = any(
            key.casefold().endswith("nextlink") and val for key, val in data.items()
        )
        if next_page or len(raw) > MAX_DOCUMENTS:
            return ReceiptRead(status="partial", issue="document_limit"), ()
        rows = tuple(_Receipt.model_validate(row) for row in raw)
        validate_receipt_day(rows, day)
    except ValidationError:
        return ReceiptRead(status="unavailable", issue="invalid_rows"), ()
    except ODataIssue as exc:
        return ReceiptRead(
            status="unavailable", issue=exc.code, http_status=exc.http_status
        ), ()
    return ReceiptRead(status="complete", documents=len(rows)), rows


def document_state(archive: bool) -> str:
    """У текущих и архивных документов строго разные сочетания флагов."""
    return (
        "Posted eq false and DeletionMark eq true"
        if archive
        else "Posted eq true and DeletionMark eq false"
    )


def report_intervals(start: date, end: date, step: int, archive_2025: bool):
    """Разбить запрос на отрезки с единым правилом отбора, границы включительны."""
    while start <= end:
        stop = min(end, start + timedelta(days=step - 1), date(start.year, 12, 31))
        yield start, stop, archive_2025 and start.year == 2025
        start = stop + timedelta(days=1)


def receipt_day_filter(day: date, *, archive: bool = False) -> str:
    """Ограничить чтение проведёнными документами за локальный день."""
    end = day + timedelta(days=1)
    return (
        f"Date ge datetime'{day}T00:00:00' and Date lt datetime'{end}T00:00:00'"
        f" and {document_state(archive)}"
    )


def validate_receipt_day(
    rows: tuple[_Receipt, ...], day: date, *, archive: bool = False
) -> None:
    """Проверить идентичность, дату и статус документов из ответа 1С."""
    if len({r.reference for r in rows}) != len(rows) or any(
        not row.reference.int
        or row.timestamp.tzinfo is not None
        or row.timestamp.date() != day
        or row.posted == archive
        or row.deleted != archive
        for row in rows
    ):
        raise ODataIssue("invalid_rows")


async def is_rub(client: httpx.AsyncClient, base: str, keys: set[UUID]) -> bool:
    """Подтвердить общий рублёвый код валюты по справочнику публикации."""
    if len(keys) != 1 or not (key := next(iter(keys))).int:
        return False
    data = await _read_json(
        client,
        base,
        f"Catalog_Валюты(guid'{key}')",
        {"$format": "json", "$select": "Code"},
    )
    return str(data.get("Code")) == "643"


async def read_odata_receipt_probe(
    settings: ODataSettings,
    day: date,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ODataReceiptProbe:
    """Прочитать только чеки и возвраты за утверждённую закрытую дату.

    Запрашиваются только заголовки проведённых документов без пометки удаления.
    Число и суммы относятся к доступным учётной записи документам. Суммы
    возвращаются только для подтверждённого общего кода RUB. Сырые ответы
    и учётные данные из процесса не выходят.
    """
    if (
        not settings.enabled
        or settings.pilot_day != day
        or day >= datetime.now(MOSCOW).date()
    ):
        raise ODataIssue("day_not_enabled")
    base = settings.endpoint()
    async with open_odata_client(settings, base, transport) as client:
        sales, sale_rows = await _read_receipts(client, base, RECEIPTS[0], day)
        returns, return_rows = (
            (sales, ())
            if sales.http_status == 401
            else await _read_receipts(client, base, RECEIPTS[1], day)
        )
        currency = None
        issue = None
        if sales.status == returns.status == "complete":
            status = "complete"
            keys = {row.currency_key for row in (*sale_rows, *return_rows)}
            if keys:
                try:
                    if await is_rub(client, base, keys):
                        currency = "RUB"
                        with localcontext() as context:
                            context.prec = 32
                            sales, returns = (
                                read.model_copy(
                                    update={
                                        "document_amount_sum": sum(
                                            (row.document_amount for row in rows),
                                            Decimal(0),
                                        )
                                    }
                                )
                                for read, rows in (
                                    (sales, sale_rows),
                                    (returns, return_rows),
                                )
                            )
                except ODataIssue:
                    pass
            if keys and currency is None:
                issue = "currency_not_confirmed"
        else:
            status = (
                "unavailable"
                if sales.status == returns.status == "unavailable"
                else "partial"
            )
    return ODataReceiptProbe(
        day=day,
        status=status,
        sales=sales,
        returns=returns,
        currency=currency,
        issue=issue,
    )
