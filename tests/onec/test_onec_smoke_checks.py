"""Smoke не должен принимать правильные числа за другую неделю/канал или live."""

from datetime import date

import pytest

from scripts.check_onec_agent import _matches_case
from src.integrations.onec.channels import ChannelService
from src.integrations.onec.retail import RetailService
from src.tools.onec import retail_view

pytestmark = pytest.mark.anyio


async def test_retail_smoke_rejects_wrong_week_or_values(settings):
    result = await RetailService(settings, "test-owner").collect(date(2026, 11, 30))
    payload = retail_view(result).model_dump(mode="json")
    assert _matches_case(payload, "complete", None)
    assert not _matches_case(payload | {"week_start": "2026-11-23"}, "complete", None)
    payload["metrics"]["revenue"]["value"] = "999777"
    assert not _matches_case(payload, "complete", None)


@pytest.mark.parametrize(
    "channel", ["online", "wholesale", "golden_apple", "production"]
)
async def test_channel_smoke_rejects_wrong_scope(settings, channel):
    result = await ChannelService(settings, "test-owner").collect(
        channel, date(2026, 11, 30)
    )
    payload = result.model_dump(mode="json")
    assert _matches_case(payload, "complete", channel)
    assert not _matches_case(payload | {"mode": "live"}, "complete", channel)
    assert not _matches_case(
        payload | {"period": {"start": "2026-11-23", "end": "2026-11-29"}},
        "complete",
        channel,
    )
    assert not _matches_case(payload | {"status": "partial"}, "complete", channel)


async def test_unavailable_smoke_requires_unknown_values(settings):
    result = await RetailService(settings, "test-owner").collect(date(2026, 12, 7))
    payload = retail_view(result).model_dump(mode="json")
    assert _matches_case(payload, "unavailable", None)
    payload["metrics"]["revenue"]["value"] = "0"
    assert not _matches_case(payload, "unavailable", None)
