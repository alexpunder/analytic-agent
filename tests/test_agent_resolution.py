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


async def test_resolve_without_network_after_first_key_check(service, monkeypatch):
    sellers = AsyncMock(return_value={"wb": "42"})
    monkeypatch.setattr(LiveRask, "sellers", sellers)
    ctx = service._context(week, *service._local_profiles()[-1], {"wb": "42"})
    first = await snapshot(service, ctx)
    second = await snapshot(service, ctx, first)
    assert (await service.create(week)).id == second.id
    assert (await service.resolve_owner_report(week)).id == second.id
    sellers.assert_awaited_once()
    monkeypatch.setattr(service, "_marketplaces", AsyncMock(return_value=(([], []),)))
    newer = await service.resolve_owner_report(week, refresh=True)
    assert (
        newer.revision == 3 and newer.parent_id == second.id and newer.status == "ready"
    )
    assert (await service.resolve_owner_report(week)).id == newer.id
    assert (await service.store.get(second.id)).revision == 2
    assert sellers.await_count == 2


async def test_concurrent_initial_load_one_snapshot(service, monkeypatch):
    import asyncio

    monkeypatch.setattr(LiveRask, "sellers", AsyncMock(return_value={"wb": "42"}))
    read = AsyncMock(return_value=(([], []),))
    monkeypatch.setattr(service, "_marketplaces", read)
    left, right = await asyncio.gather(service.create(week), service.create(week))
    assert left.id == right.id and "ready" in (left.status, right.status)
    read.assert_awaited_once()


async def test_focus_after_reload_and_failed_turn(service, monkeypatch):
    from pydantic_ai.messages import (
        ModelRequest,
        ModelResponse,
        TextPart,
        ToolReturnPart,
    )

    from src.agent.runtime import create_runtime
    from src.memory.models import Conversation
    from src.reports.owners.focus import report_focus
    from src.tools.working_owners import working_chat_tools

    app = AppSettings(
        _env_file=None,
        owner_id="test",
        owner_reports_db_path=service.store.path,
        memory_db_path=service.store.path.parent / "dialogs",
    )
    runtime = create_runtime(app)
    first = await snapshot(
        service, service._context(week, *service._local_profiles()[-1], {"wb": "42"})
    )
    second = await snapshot(service, first.context, first)
    await snapshot(service, first.context, second)
    history = [
        ModelResponse(parts=[TextPart("отчёт")], metadata={"owner_report_id": s.id})
        for s in (first, second)
    ]
    history.extend(ModelResponse(parts=[TextPart("...")]) for _ in range(10))
    history.append(
        ModelRequest(
            parts=[ToolReturnPart("get_owner_report", {"notice": "недоступно"})]
        )
    )
    await runtime.memory.save_conversation(
        Conversation(id="one", title="А", history=history)
    )
    restored = await runtime.memory.load_conversation("one")
    assert report_focus(restored.history) == (second.id, first.id)
    assert not report_focus([])

    def tool(focus):
        return next(
            t.function
            for t in working_chat_tools(runtime, focus).definitions
            if t.name == "get_owner_report"
        )

    read = tool(report_focus(restored.history))
    assert (await read()).run.id == second.id
    assert (await read(selection="previous")).run.id == first.id
    assert (await read(selection="latest")).run.revision == 3
    assert (await tool(())()).run is None


async def test_reporting_dialog_with_real_store(service, monkeypatch):
    from pydantic_ai.messages import ModelRequest, ToolReturnPart

    from src.agent.runtime import create_runtime
    from src.reports.owners.constants import ChannelId
    from src.reports.owners.focus import report_focus
    from src.reports.owners.hybrid_sections import WeeklyObservation
    from src.tools.working_owners import working_chat_tools

    sellers = AsyncMock(return_value={"ozon": "42"})
    monkeypatch.setattr(LiveRask, "sellers", sellers)

    async def observations(ctx, *args):
        sources = [
            service._source(ctx, "rask-ozon", p, snapshot_id="fixture")
            for p in ctx.periods.distinct_periods
        ]
        rows = [
            WeeklyObservation(
                ChannelId.OZON, "revenue", 100 + i * 25, s, primary_revenue=True
            )
            for i, s in enumerate(sources)
        ]
        return ((sources, rows),)

    read = AsyncMock(side_effect=observations)
    monkeypatch.setattr(service, "_marketplaces", read)
    monkeypatch.setattr(
        "src.tools.working_owners.working_report_service", lambda *a, **kw: service
    )
    monkeypatch.setattr(
        "src.reports.owners.periods.moscow_today", lambda: date(2025, 12, 9)
    )
    app = AppSettings(
        _env_file=None,
        owner_id="test",
        owner_reports_db_path=service.store.path,
        memory_db_path=service.store.path.parent / "dialogs",
    )
    runtime = create_runtime(app)
    history = []

    async def ask(name, **args):
        tool = next(
            t.function
            for t in working_chat_tools(runtime, report_focus(history)).definitions
            if t.name == name
        )
        view = await tool(**args)
        history.append(
            ModelRequest(parts=[ToolReturnPart(name, view.model_dump(mode="json"))])
        )
        assert view.run and view.run.status == "ready", view.notice
        return view

    weekly = await ask("create_owner_report", period="last_closed")
    assert weekly.run.period.start == week.week_start
    revenue = await ask("get_owner_report", metric="revenue")
    assert revenue.run.id == weekly.run.id
    ozon = await ask("get_owner_report", metric="revenue", dimension="ozon")
    assert any("100" in f.text and "25" in f.text for f in ozon.facts)
    same = await ask("create_owner_report", week_start=week.week_start)
    assert same.run.id == weekly.run.id
    read.assert_awaited_once()
    month = await ask(
        "create_owner_report", calendar_kind="month", period="last_closed"
    )
    assert month.run.period.start == date(2025, 11, 1)
    back = await ask("get_owner_report", selection="previous")
    assert back.run.id == weekly.run.id
    assert sellers.await_count == read.await_count == 2


async def test_failure_is_not_a_ready_snapshot_and_retry_is_possible(
    service, monkeypatch
):
    monkeypatch.setattr(LiveRask, "sellers", AsyncMock(return_value={"wb": "42"}))
    read = AsyncMock(side_effect=[OSError("test"), (([], []),)])
    monkeypatch.setattr(service, "_marketplaces", read)
    broken = await service.resolve_owner_report(week)
    assert broken.status == "failed" and await service.find(week) is None
    retry = await service.resolve_owner_report(week)
    assert retry.status == "ready" and retry.attempt == 2
    assert retry.id == broken.id


async def test_all_sections_and_methodology_are_available_offline(service):
    from src.reports.owners.constants import SectionId
    from src.reports.owners.discussion import snapshot_facts
    from src.reports.owners.weasy_pdf import render_print_html

    report = await snapshot(
        service, service._context(week, *service._local_profiles()[-1], {"wb": "42"})
    )
    for section in SectionId:
        answer = snapshot_facts(report, section, "", "")
        assert answer.run.id == report.id
        assert answer.facts or answer.notice
    method = snapshot_facts(report, SectionId.METHODOLOGY, "average_check", "")
    assert any("число чеков" in f.text for f in method.facts)
    assert render_print_html(report).count('class="report-section"') == 7


async def test_channel_contributions_and_zero_base(service):
    from src.reports.owners.comparison import compare_revenue_facts
    from src.reports.owners.constants import ChannelId
    from src.reports.owners.hybrid_sections import WeeklyObservation

    async def make(day, seller):
        ctx = service._context(
            report_request("week", start=day),
            *service._local_profiles()[-1],
            {"wb": seller, "ozon": "2"},
        )
        claim = await service.store.claim(ctx, parent=None)
        sources = []
        rows = []
        for channel, values in (
            (ChannelId.WB, (100, 140, 0)),
            (ChannelId.OZON, (80, 50, 0)),
        ):
            for period, v in zip(ctx.periods.distinct_periods, values, strict=True):
                src = service._source(
                    ctx, f"rask-{channel}", period, snapshot_id="fixture"
                )
                sources.append(src)
                rows.append(
                    WeeklyObservation(channel, "revenue", v, src, primary_revenue=True)
                )
        report = build_hybrid_report(
            ctx,
            report_id=claim.run.id,
            created_at=claim.run.created_at,
            sources=tuple(sources),
            observations=tuple(rows),
        )
        await service.store.finish(claim.run, report)
        return report

    first = await make(date(2025, 12, 1), "1")
    second = await make(date(2025, 11, 3), "3")
    from src.reports.owners.comparison import deviation_facts

    drivers = deviation_facts(first, "previous", "drivers", "ozon")
    assert drivers.show_all
    assert "30" in drivers.facts[0].text and "не установлена" in drivers.notice
    assert deviation_facts(first, "previous", "stores").notice
    assert deviation_facts(first, "selected", "drivers", "wb").notice
    result = compare_revenue_facts(first, "previous")
    assert "-10 ₽" in result.facts[0].text
    assert "-40 ₽" in result.facts[1].text
    assert "30 ₽" in result.facts[2].text
    assert "нулевой" in compare_revenue_facts(first, "year_ago").facts[0].text
    paired = compare_revenue_facts(first, "selected", second)
    assert [f.id for f in paired.facts] == ["total", "change-ozon"]
    assert compare_revenue_facts(first, "selected", first).notice


async def test_chat_pdf_is_versioned_cached_and_recreated(
    service, tmp_path, monkeypatch
):
    from unittest.mock import Mock

    from src.chat.documents import document_path
    from src.chat.messages import Message

    app = AppSettings(
        _env_file=None, owner_id="test", owner_reports_db_path=service.store.path
    )
    render = Mock(return_value=b"%PDF-fixture")
    monkeypatch.setattr("src.chat.documents.export_report_pdf", render)
    first = await snapshot(
        service, service._context(week, *service._local_profiles()[-1], {"wb": "42"})
    )
    second = await snapshot(service, first.context, first)

    async def path(report):
        return await document_path(
            app,
            Message(role="assistant", owner_report_id=report.id, attachment=True),
            directory=tmp_path,
        )

    original = await path(first)
    assert original == await path(first)
    render.assert_called_once()
    assert await path(second) != original
    original.unlink()
    assert (await path(first)).read_bytes() == b"%PDF-fixture"
    assert render.call_count == 3


@pytest.mark.parametrize("index", range(4))
async def test_quick_summary_without_llm(service, monkeypatch, index, tmp_path):
    from src.agent.runtime import create_runtime
    from src.chat.messages import new_dialog
    from src.chat.summaries import summary_cards
    from src.chat.turn import Chat
    from src.reports.owners.focus import report_focus

    monkeypatch.setattr(
        "src.reports.owners.hybrid.working_report_service", lambda *a, **kw: service
    )
    monkeypatch.setattr("src.chat.documents.PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(
        "src.chat.documents.export_report_pdf", lambda *a, **kw: b"%PDF-fixture"
    )
    monkeypatch.setattr(LiveRask, "sellers", AsyncMock(return_value={"wb": "42"}))
    read = AsyncMock(return_value=(([], []),))
    monkeypatch.setattr(service, "_marketplaces", read)
    app = AppSettings(
        _env_file=None,
        owner_id="test",
        owner_reports_db_path=service.store.path,
        memory_db_path=tmp_path / "dialogs",
    )
    runtime = create_runtime(app)
    card = summary_cards(today=date(2025, 12, 22))[index]
    ids = set()
    for _ in range(2):
        chat = Chat(runtime, new_dialog())
        result = await chat.ask(card.title + " · " + card.dates, card=card)
        assert not result.failed and result.attachment and result.document_name
        saved = await runtime.memory.load_conversation(chat.dialog.id)
        assert report_focus(saved.history) == (result.owner_report_id,)
        ids.add(result.owner_report_id)
    assert len(ids) == 1
    from src.tools.working_owners import working_chat_tools

    monkeypatch.setattr(
        "src.tools.working_owners.working_report_service", lambda *a, **kw: service
    )
    monkeypatch.setattr(
        "src.reports.owners.periods.moscow_today", lambda: date(2025, 12, 22)
    )
    tools = {
        t.name: t.function
        for t in working_chat_tools(runtime, report_focus(saved.history)).definitions
    }
    same = await tools["create_owner_report"](
        calendar_kind=card.kind, period="last_closed"
    )
    assert same.run.id == result.owner_report_id
    assert (await tools["get_owner_report"](metric="revenue")).run.id == same.run.id
    read.assert_awaited_once()


async def test_archive_rejects_demo_and_foreign_claims_and_recovers_failed_attempt(
    service,
):
    import asyncio

    ctx = service._context(week, *service._local_profiles()[-1], {"wb": "42"})
    store = service.store
    for changes in (
        {"owner_id": "other"},
        {"mode": "mock"},
        {"bindings": (ctx.bindings[0].model_copy(update={"mode": "mock"}),)},
    ):
        with pytest.raises(ValueError):
            await store.claim(ctx.model_copy(update=changes), parent=None)
    claims = await asyncio.gather(*(store.claim(ctx, parent=None) for _ in range(2)))
    assert sum(c.acquired for c in claims) == 1
    assert claims[0].run.id == claims[1].run.id
    first = claims[0].run
    await store.fail(first, "interrupted")
    assert await store.get(first.id) is None
    retry = await store.claim(ctx, parent=None)
    assert retry.acquired and retry.run.id == first.id and retry.run.attempt == 2
    await store.fail(first, "late_failure")
    assert (await store.status(first.id)).status == "running"
    await store.fail(retry.run, "interrupted")
