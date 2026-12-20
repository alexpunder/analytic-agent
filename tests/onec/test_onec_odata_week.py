"""Проверки полноты и границ недельного чтения без рабочей 1С."""

import re
from datetime import date
from decimal import Decimal

import httpx
import pytest

from src.integrations.onec.odata import (
    ITEM_RESOURCE,
    RECEIPTS,
    STORE_RESOURCE,
    ODataIssue,
    ODataSettings,
)
from src.integrations.onec.odata_week import read_odata_week_audit

pytestmark = pytest.mark.anyio
MONDAY = date(2026, 11, 30)
KEY = "10000000-0000-0000-0000-000000000001"
OTHER = "10000000-0000-0000-0000-000000000002"
EMPTY = "00000000-0000-0000-0000-000000000000"


@pytest.fixture
def settings():
    return ODataSettings(
        _env_file=None,
        enabled=True,
        web_url="https://onec.example.test/base/",
        username="read",
        password="demo",
    )


def _header():
    return {
        "Ref_Key": KEY,
        "Date": f"{MONDAY}T11:00:00",
        "Posted": True,
        "DeletionMark": False,
        "СуммаДокумента": "19.91",
        "ВалютаДокумента_Key": KEY,
        "СтруктурнаяЕдиница_Key": KEY,
    }


def _line():
    return {
        "Ref_Key": KEY,
        "LineNumber": "1",
        "Номенклатура_Key": KEY,
        "Количество": "1",
        "Сумма": "20.01",
        "Всего": "19.91",
        "СтруктурнаяЕдиница_Key": EMPTY,
    }


def _endpoint(
    request, modify_lines=None, rub=True, item_kind="Запас", include_return=False
):
    resource = request.url.path.rsplit("/", 1)[-1]
    query = request.url.params
    assert request.method == "GET" and not request.content
    if resource == ITEM_RESOURCE:
        rows = [{"Ref_Key": KEY, "ТипНоменклатуры": item_kind}] if item_kind else []
        return httpx.Response(200, json={"odata.count": str(len(rows)), "value": rows})
    if resource == STORE_RESOURCE:
        row = {"Ref_Key": KEY, "ТипСтруктурнойЕдиницы": "Розница"}
        return httpx.Response(200, json={"odata.count": "1", "value": [row]})
    if resource.startswith("Catalog_Валюты("):
        assert query["$select"] == "Code"
        return httpx.Response(200, json={"Code": "643" if rub else "840"})
    assert query["$inlinecount"] == "allpages"
    if resource.endswith("_Запасы"):
        assert query["$filter"] == f"Ref_Key eq guid'{KEY}'"
        line = _line()
        if resource == f"{RECEIPTS[1]}_Запасы":
            assert include_return
            line |= {"Количество": "0.5", "Сумма": "5.01", "Всего": "5.01"}
        else:
            assert resource == f"{RECEIPTS[0]}_Запасы"
        data = {"odata.count": "1", "value": [line]}
        return httpx.Response(200, json=modify_lines(data) if modify_lines else data)
    assert resource in RECEIPTS
    date_filter = re.search(r"Date ge datetime'(\d{4}-\d{2}-\d{2})", query["$filter"])
    assert (
        date_filter and "Posted eq true and DeletionMark eq false" in query["$filter"]
    )
    rows = []
    if date_filter[1] == str(MONDAY):
        if resource == RECEIPTS[0]:
            rows = [_header()]
        elif include_return:
            rows = [_header() | {"СуммаДокумента": "5.01"}]
    return httpx.Response(200, json={"odata.count": str(len(rows)), "value": rows})


async def test_week_audit_checks_line_reconciliation_and_omits_raw_data(settings):
    audit = await read_odata_week_audit(
        settings, MONDAY, transport=httpx.MockTransport(_endpoint)
    )
    assert audit.currency == "RUB" and audit.business_verified is False
    assert audit.week_end_exclusive == date(2026, 12, 7)
    assert audit.sales.documents == audit.sales.stock_lines == 1
    assert audit.sales.documents_without_store == 0
    assert audit.sales.lines_without_store == 1
    assert audit.sales.documents_with_different_stock_amount == 1
    assert audit.sales.documents_with_different_stock_total == 0
    assert (
        audit.sales.stock_total_sum
        == audit.sales.document_amount_sum
        == Decimal("19.91")
    )
    assert audit.returns.documents == 0
    assert audit.candidate.net_revenue == Decimal("19.91")
    assert audit.candidate.sale_documents_with_included_lines == 1
    assert KEY not in audit.model_dump_json()


async def test_unconfirmed_currency_omits_monetary_diagnostics(settings):
    audit = await read_odata_week_audit(
        settings,
        MONDAY,
        transport=httpx.MockTransport(lambda r: _endpoint(r, rub=False)),
    )
    assert audit.currency is None
    assert audit.sales.document_amount_sum is None
    assert audit.sales.stock_amount_sum is None
    assert audit.sales.documents_with_different_stock_total is None
    assert audit.candidate is None


async def test_service_amount_and_quantity_are_separate_from_stock_units(settings):
    transport = httpx.MockTransport(lambda r: _endpoint(r, item_kind="Услуга"))
    audit = await read_odata_week_audit(settings, MONDAY, transport=transport)
    assert audit.candidate.net_revenue == Decimal("19.91")
    assert audit.candidate.net_stock_quantity == 0
    assert audit.candidate.net_quantity_including_services == 1


async def test_returns_reduce_revenue_and_units_but_preserve_sale_count(settings):
    transport = httpx.MockTransport(lambda r: _endpoint(r, include_return=True))
    audit = await read_odata_week_audit(settings, MONDAY, transport=transport)
    assert audit.returns.documents == 1
    assert audit.candidate.net_revenue == Decimal("14.90")
    assert audit.candidate.net_stock_quantity == Decimal("0.5")
    assert audit.candidate.sale_documents_with_included_lines == 1


@pytest.mark.parametrize("item_kind", ["ПодарочныйСертификат", "", "НеизвестныйТип"])
async def test_certificate_exclusion_requires_resolved_item_type(settings, item_kind):
    transport = httpx.MockTransport(lambda r: _endpoint(r, item_kind=item_kind))
    audit = await read_odata_week_audit(settings, MONDAY, transport=transport)
    if item_kind == "ПодарочныйСертификат":
        assert (
            audit.candidate.net_revenue
            == audit.candidate.sale_documents_with_included_lines
            == 0
        )
    else:
        assert audit.candidate is None
        assert audit.candidate_issues == ("item_type_not_confirmed",)


@pytest.mark.parametrize(
    ("patch", "code"),
    [
        ({"odata.count": "2"}, "incomplete_collection"),
        ({"odata.nextLink": "https://other.invalid/private"}, "incomplete_collection"),
        ({"value": [_line() | {"Ref_Key": OTHER}]}, "invalid_rows"),
        ({"odata.count": "2", "value": [_line(), _line()]}, "invalid_rows"),
    ],
)
async def test_rejects_incomplete_or_unbound_lines(settings, patch, code):
    with pytest.raises(ODataIssue, match=code):
        await read_odata_week_audit(
            settings,
            MONDAY,
            transport=httpx.MockTransport(lambda r: _endpoint(r, lambda d: d | patch)),
        )


async def test_invalid_week_is_rejected_before_network(settings):
    def endpoint(request):
        pytest.fail("Неделя должна быть отклонена до обращения к 1С")

    for day in (date(2026, 12, 1), date(9999, 12, 27)):
        with pytest.raises(ODataIssue, match="week_not_enabled"):
            await read_odata_week_audit(
                settings, day, transport=httpx.MockTransport(endpoint)
            )
