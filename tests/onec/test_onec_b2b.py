"""Опт/ЗЯ: раздельные ID, концентрация по полному набору до ограничения вывода."""

from datetime import date
from decimal import Decimal

import pytest

from src.integrations.onec.channels import ChannelService

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    "channel, expected, clients", [("wholesale", 2100, 6), ("golden_apple", 2000, 1)]
)
async def test_b2b_selection_and_full_concentration(
    settings, channel, expected, clients
):
    service = ChannelService(settings, "test-owner")
    result = await service.collect(channel, date(2026, 11, 30))
    assert result.metrics["revenue"] == expected
    assert result.metrics["unique_clients"] == clients
    assert result.metrics["shipment_documents"] == clients
    assert result.metrics["top5_share"] == (
        Decimal("95.24") if channel == "wholesale" else 100
    )
    assert len(result.customers) <= 5
    assert result.truncated == (channel == "wholesale")
    assert (await service.get(result.snapshot_id)) == result
