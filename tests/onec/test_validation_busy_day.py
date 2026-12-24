from datetime import date

import pytest

from src.integrations.onec import odata_week as api


@pytest.mark.anyio
@pytest.mark.parametrize("problem", ["ok", "lost", "time", "truncated"])
async def test_busy_day_preserves_original_count(monkeypatch, problem):
    calls = []

    async def read(client, base, resource, fields, query, limit):
        assert query.startswith("archive") and limit == 500
        calls.append(query)
        if len(calls) == 1:
            if problem == "truncated":
                raise api.ODataIssue("incomplete_collection")
            raise api._BusyDay(501)
        if len(calls) == 2:
            return [{"Date": "2025-12-25T10:00:00"}] * 250
        stamp = "2025-12-25T11:00:00" if problem == "time" else "2025-12-25T12:00:00"
        return [{"Date": stamp}] * (250 if problem == "lost" else 251)

    monkeypatch.setattr(api, "_counted_rows", read)
    job = api._day_headers(
        None, None, api.RECEIPTS[0], (), "archive", date(2025, 12, 25)
    )
    if problem == "ok":
        assert len(await job) == 501
    else:
        with pytest.raises(api.ODataIssue):
            await job
    assert len(calls) == (1 if problem == "truncated" else 3)
