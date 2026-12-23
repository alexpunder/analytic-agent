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
