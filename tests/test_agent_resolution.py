"""Поиск рабочих снимков в локальном архиве с изолированными источниками."""

from datetime import date
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from src.core.config import AppSettings
from src.integrations.marketplaces.rask_live import LiveRask
from src.reports.owners.hybrid import hybrid_archive, working_report_service
from src.reports.owners.hybrid_sections import build_hybrid_report
from src.reports.owners.periods import report_request

pytestmark = pytest.mark.anyio
week = report_request("week", start=date(2025, 12, 1))


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setenv("RASK_MODE", "live")
    monkeypatch.setenv("RASK_API_KEY", "synthetic")
    app = AppSettings(
        _env_file=None,
        owner_id="test",
        owner_reports_db_path=tmp_path / "archive",
        memory_db_path=tmp_path / "memory",
    )
    return working_report_service(
        app, hybrid_archive(app.owner_reports_db_path, app.owner_id)
    )


async def snapshot(service, context, parent=None):
    claim = await service.store.claim(context, parent=parent)
    run = claim.run
    report = build_hybrid_report(
        context,
        report_id=run.id,
        created_at=run.created_at,
        revision=run.revision,
        parent_id=run.parent_id,
        sources=(),
        observations=(),
    )
    await service.store.finish(run, report)
    return report


async def test_exact_revision_and_rask_scope(service, monkeypatch):
    sellers = AsyncMock(return_value={"wb": "42"})
    monkeypatch.setattr(LiveRask, "sellers", sellers)
    assert await service.find(week) is None
    ids = service._local_profiles()[-1]
    ctx = service._context(week, *ids, await service._inputs(offline=False))
    first = await snapshot(service, ctx)
    second = await snapshot(service, ctx, first)
    await snapshot(
        service,
        service._context(
            week.model_copy(update={"include_yoy": False}), *ids, {"wb": "42"}
        ),
    )
    assert (await service.find(week)).id == second.id
    assert (await service.store.get(first.id)).revision == 1
    assert not await service.find(report_request("week", start=date(2025, 12, 8)))
    assert not await service.store.latest_ready(
        ctx.model_copy(update={"methodology_version": "old"})
    )
    assert not await hybrid_archive(service.store.path, "other").latest_ready(ctx)
    assert not await service.store.latest_ready(
        service._context(week, *ids, {"wb": "43"})
    )
    service.marketplace.rask_api_key = SecretStr("changed")
    assert await service.find(week) is None
    sellers.assert_awaited_once()
