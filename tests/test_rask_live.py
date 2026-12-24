"""Рабочий транспорт РАСК на синтетических ответах без ключей компании."""

import json
from datetime import date

import httpx
import pytest
from pydantic import SecretStr

from src.integrations.marketplaces.rask_api import SELLERS, WEEKLY
from src.integrations.marketplaces.rask_data import RaskError
from src.integrations.marketplaces.rask_live import LiveRask, combine

pytestmark = pytest.mark.anyio
start, end = date(2026, 11, 30), date(2026, 12, 6)


async def test_live_calendar_and_split():
    def handle(req):
        assert req.headers["x-api-key"] == "fixture"
        if req.url.path == SELLERS:
            return httpx.Response(
                200, json={"sellers": [{"foreignSellerId": "2", "marketplaceId": 2}]}
            )
        assert req.url.path == WEEKLY
        stamps = req.url.params.get_list("dateEndWeekWb")
        assert stamps == ["2026-11-30T00:00:00Z", "2026-12-06T00:00:00Z"]
        periods = [
            {"dateEndWeekWb": t, "periodName": f"49 ({label})"}
            for t, label in zip(stamps, ["30.11-30.11", "01.12-06.12"], strict=True)
        ]
        return httpx.Response(
            200,
            json={
                "periods": periods,
                "details": [
                    dict(p, realizatsiyaSht=1, realizatsiyaDoSppSum=12) for p in periods
                ],
                "currency": "RUB",
            },
        )

    async with LiveRask(
        SecretStr("fixture"), transport=httpx.MockTransport(handle)
    ) as api:
        assert await api.sellers() == {"wb": "2"}
        parts = await api.weekly("wb", "2", start, end)
        assert combine(parts, start, end).revenue == 24
        parts.pop(start)
        assert combine(parts, start, end) is None


@pytest.mark.parametrize("error", [401, 403, 302, 429])
async def test_live_refuses_redirect_and_errors(error):
    def handle(req):
        return httpx.Response(
            error,
            headers={"Location": "https://example.com", "Retry-After": "500"},
            text="sensitive",
        )

    async with LiveRask(
        SecretStr("fixture"), transport=httpx.MockTransport(handle)
    ) as api:
        with pytest.raises(RaskError, match=str(error)) as e:
            await api.sellers()
        assert "sensitive" not in str(e.value)


@pytest.mark.parametrize("bad", [True, False])
async def test_live_all_pages(bad):
    def handle(req):
        params = json.loads(req.content)
        assert params["orderBy"][0]["aobv2Type"] == "AOBV2ArtikulPostavschika"
        page = params["page"]
        offset = 0 if bad or page == 1 else 100
        return httpx.Response(
            200,
            json={
                "currency": "RUB",
                "total": 101,
                "reports": [
                    {"artikul": str(i + offset), "marketplaceId": 2}
                    for i in range(100 if page == 1 else 1)
                ],
            },
        )

    async with LiveRask(
        SecretStr("fixture"), transport=httpx.MockTransport(handle)
    ) as api:
        if bad:
            with pytest.raises(RaskError, match="Повтор"):
                await api.products("wb", "2", start, end)
        else:
            assert len(await api.products("wb", "2", start, end)) == 101


@pytest.mark.parametrize("complete", [True, False])
async def test_calendar_keeps_opiu_sales_and_uses_matching_week_parts_for_orders_and_profit(
    complete,
):
    from src.integrations.marketplaces.rask_live import GENERAL, OPIU

    def handle(req):
        if req.url.path == OPIU:
            return httpx.Response(
                200,
                json={
                    "currency": "RUB",
                    "opiu": [
                        {
                            "nachaloMes": "2026-11-01T00:00:00Z",
                            "realizaciyaDoSppSum": 100,
                            "itogoKolvoRealizovannogoTovaraSht": 5,
                            "operacionnayaPribylEbitdaSum": 99,
                            "zakazySht": 40,
                            "sebestoimostSum": -30,
                        }
                    ],
                },
            )
        if req.url.path == GENERAL:
            return httpx.Response(200, json={"details": []})
        assert req.url.path == WEEKLY
        stamps = req.url.params.get_list("dateEndWeekWb")
        periods = [
            {
                "dateEndWeekWb": t,
                "periodName": f"Месяц ({a:02}.11-{int(t[8:10]):02}.11)",
            }
            for t, a in zip(stamps, [1, 2, 9, 16, 23, 30], strict=True)
        ]
        return httpx.Response(
            200,
            json={
                "currency": "RUB",
                "periods": periods,
                "details": [
                    dict(
                        p,
                        realizatsiyaSht=1,
                        realizatsiyaDoSppSum=20,
                        zakazySht=3,
                        zakazyDoSppSum=25,
                        operatsionnayaPribylSum=-1,
                    )
                    for p in periods
                    if complete or p != periods[1]
                ],
            },
        )

    async with LiveRask(
        SecretStr("fixture"), transport=httpx.MockTransport(handle)
    ) as api:
        totals, notes, _ = await api.period(
            "wb", "2", date(2026, 11, 1), date(2026, 11, 30), calendar=True
        )
        assert (totals.revenue, totals.realized_units, totals.cost, totals.ebitda) == (
            100,
            5,
            30,
            99,
        )
        if complete:
            assert (totals.orders_units, totals.orders_value, totals.profit) == (
                18,
                150,
                -6,
            )
            assert "40 шт." in notes
        else:
            assert (
                totals.orders_units == 40
                and totals.orders_value is totals.profit is None
            )


@pytest.mark.parametrize(
    "own,eaes,expected", [(0, 2, 12), (1, 2, None), (0, None, None)]
)
async def test_partial_month_uses_sale_cost_plus_eaes_only_when_known(
    own, eaes, expected
):
    from src.integrations.marketplaces.rask_api import GENERAL

    def handle(req):
        assert req.url.path == GENERAL
        return httpx.Response(
            200,
            json={
                "currency": "RUB",
                "details": [{"date": "2026-12-01T00:00:00Z"}],
                "banner": {
                    "vsyaStoimostRealizovannogoTovaraDoSppSum": 20,
                    "realizatsiyaSht": "2",
                    "sebestoimostProdazhiSum": 10,
                    "sebestoimostVykupovEaesSum": eaes,
                    "sebestoimostSamovykupovSum": own,
                    "sebestoimostZakazovSum": 37,
                },
            },
        )

    async with LiveRask(
        SecretStr("fixture"), transport=httpx.MockTransport(handle)
    ) as api:
        totals, _ = await api.general("ozon", "2", date(2026, 12, 1), date(2026, 12, 1))
        assert totals.cost == expected
