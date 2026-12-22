"""Контроль источника недельных рядов без запросов к рабочей 1С."""

import re
from datetime import date
from decimal import Decimal
from uuid import UUID

import httpx
import pytest

from src.analytics.demand_history import build_demand_history
from src.integrations.onec.odata import (
    DEMAND_UNIT_RESOURCE,
    ITEM_RESOURCE,
    RECEIPTS,
    SALES_REGISTER,
    STORE_RESOURCE,
    ODataIssue,
    ODataSettings,
)
from src.integrations.onec.odata_demand import (
    UNIT_TYPE,
    compare_demand_week_with_register,
    read_odata_demand_history,
)

pytestmark = pytest.mark.anyio
ITEM = UUID(int=1)
CATEGORY = UUID(int=2)
UNIT = UUID(int=3)
STORE = UUID(int=4)
RECEIPT = UUID(int=5)


@pytest.fixture
def settings():
    return ODataSettings(
        _env_file=None,
        enabled=True,
        web_url="https://onec.example.test/base/",
        username="read",
        password="demo",
    )


def _mock_publication(wrong_unit=False, fail_last_week=False):
    observed_day = "2025-11-10"
    zero_day = "2025-11-17"

    def endpoint(request):
        assert request.method == "GET" and not request.content
        resource = request.url.path.rsplit("/", 1)[-1]
        query = request.url.params
        rows = []
        if resource == ITEM_RESOURCE:
            rows = [
                {
                    "Ref_Key": str(ITEM),
                    "ТипНоменклатуры": "Запас",
                    "КатегорияНоменклатуры_Key": str(CATEGORY),
                    "ЕдиницаИзмерения_Key": str(UNIT),
                    "ИспользоватьНаборыЕдиницИзмерения": False,
                }
            ]
        elif resource == DEMAND_UNIT_RESOURCE:
            rows = [{"Ref_Key": str(UNIT), "Code": "796", "Description": "шт"}]
        elif resource == STORE_RESOURCE:
            rows = [
                {
                    "Ref_Key": str(STORE),
                    "ТипСтруктурнойЕдиницы": "Розница",
                    "Description": "Пилотная точка",
                }
            ]
        elif resource in RECEIPTS:
            day = re.search(r"Date ge datetime'(\d{4}-\d{2}-\d{2})", query["$filter"])[
                1
            ]
            assert "Posted eq true and DeletionMark eq false" in query["$filter"]
            if fail_last_week and day == zero_day:
                raise httpx.ReadTimeout("source unavailable")
            if day == observed_day or (day == zero_day and resource == RECEIPTS[0]):
                rows = [
                    {
                        "Ref_Key": str(RECEIPT if day == observed_day else UUID(int=6)),
                        "Date": f"{day}T11:00:00",
                        "Posted": True,
                        "DeletionMark": False,
                        "СуммаДокумента": "1000",
                        "ВалютаДокумента_Key": str(UUID(int=7)),
                        "СтруктурнаяЕдиница_Key": str(STORE),
                    }
                ]
        else:
            assert resource in {f"{kind}_Запасы" for kind in RECEIPTS}
            assert f"Номенклатура_Key eq guid'{ITEM}'" in query["$filter"]
            if str(RECEIPT) in query["$filter"]:
                rows = [
                    {
                        "Ref_Key": str(RECEIPT),
                        "LineNumber": "1",
                        "Номенклатура_Key": str(ITEM),
                        "Количество": "100"
                        if resource.startswith(RECEIPTS[0] + "_")
                        else "3",
                        "Сумма": "1000",
                        "Всего": "1000",
                        "СтруктурнаяЕдиница_Key": str(STORE),
                        "Характеристика_Key": str(UUID(int=0)),
                        "ЕдиницаИзмерения": str(UUID(int=9) if wrong_unit else UNIT),
                        "ЕдиницаИзмерения_Type": UNIT_TYPE,
                        "НоменклатураНабора_Key": str(UUID(int=0)),
                    }
                ]
        return httpx.Response(200, json={"odata.count": len(rows), "value": rows})

    return httpx.MockTransport(endpoint)


async def test_history_reader_keeps_no_coverage_separate_from_zero(settings):
    result = await read_odata_demand_history(
        settings,
        frozenset({ITEM}),
        date(2025, 11, 3),
        date(2025, 11, 24),
        transport=_mock_publication(),
    )

    history = build_demand_history(result)
    assert history.mode == "observed"
    assert [row.net_units for row in history.weeks] == [None, Decimal(97), Decimal(0)]
    assert all(str(RECEIPT) not in row.row_id for row in result.movements)


async def test_history_reader_refuses_incompatible_unit(settings):
    with pytest.raises(ODataIssue, match="demand_line_quantity_not_comparable"):
        await read_odata_demand_history(
            settings,
            frozenset({ITEM}),
            date(2025, 11, 10),
            date(2025, 11, 17),
            transport=_mock_publication(wrong_unit=True),
        )


async def test_history_reader_keeps_good_weeks_after_transport_failure(settings):
    result = await read_odata_demand_history(
        settings,
        frozenset({ITEM}),
        date(2025, 11, 10),
        date(2025, 11, 24),
        transport=_mock_publication(fail_last_week=True),
    )
    history = build_demand_history(result)
    assert [row.net_units for row in history.weeks] == [Decimal(97), None]
    assert [(issue.week_start, issue.code) for issue in history.week_issues] == [
        (date(2025, 11, 17), "transport")
    ]


async def test_register_compares_sales_and_returns_separately(settings):
    week = date(2025, 11, 10)
    data = await read_odata_demand_history(
        settings,
        frozenset({ITEM}),
        week,
        date(2025, 11, 17),
        transport=_mock_publication(),
    )

    def register_transport(sale, returned):
        def endpoint(request):
            assert request.method == "GET" and not request.content
            assert request.url.path.endswith(SALES_REGISTER)
            filter_text = request.url.params["$filter"]
            assert f"Номенклатура_Key eq guid'{ITEM}'" in filter_text
            is_sale = f"'StandardODATA.{RECEIPTS[0]}'" in filter_text
            row = {
                "Recorder": str(RECEIPT),
                "Recorder_Type": f"StandardODATA.{RECEIPTS[0 if is_sale else 1]}",
                "Period": "2025-11-10T11:00:00",
                "Active": True,
                "LineNumber": "1",
                "Номенклатура_Key": str(ITEM),
                "Характеристика_Key": str(UUID(int=0)),
                "Количество": sale if is_sale else returned,
                "Сумма": "0",
            }
            return httpx.Response(200, json={"odata.count": 1, "value": [row]})

        return httpx.MockTransport(endpoint)

    assert await compare_demand_week_with_register(
        settings, data, week, transport=register_transport("100", "-3")
    )
    assert not await compare_demand_week_with_register(
        settings, data, week, transport=register_transport("101", "-4")
    )
