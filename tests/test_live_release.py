"""Сквозные границы рабочего выпуска без обращения к сервисам компании."""

from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic_ai.messages import ModelRequest, ToolReturnPart

from scripts.run_weekly_report import working_release
from src.agent.runtime import create_runtime
from src.core.config import AppSettings
from src.integrations.marketplaces.rask_data import RaskValues
from src.integrations.marketplaces.rask_live import LiveRask
from src.reports.assortment import (
    Catalog,
    Product,
    historical_article,
    latest,
    save_version,
)
from src.reports.owners.grounding import owner_answer
from src.reports.owners.hybrid import hybrid_archive
from src.reports.owners.models import ReportRunRef, WeekPeriod
from src.reports.owners.schedule import WeeklyReportSchedule, plan_weekly_report
from src.tools.products import product_facts
from src.tools.working_owners import working_chat_tools

pytestmark = pytest.mark.anyio
week = WeekPeriod(start="2026-11-30", end="2026-12-06")
run = ReportRunRef(
    id="one",
    revision=1,
    status="ready",
    data_status="partial",
    mode="hybrid",
    period=week,
)


async def test_history_partial_is_separate_and_scoped(tmp_path, monkeypatch):
    monkeypatch.setenv("RASK_MODE", "live")
    monkeypatch.setenv("RASK_API_KEY", "fixture")

    async def read(self, route, params=None):
        assert route.endswith("/filters") and params == {"wbSellerIds": "22"}
        return {"artikulsPostavschika": ["X", "X", "Y"]}

    monkeypatch.setattr(LiveRask, "read", read)
    monkeypatch.setattr(LiveRask, "sellers", AsyncMock(return_value={"wb": "22"}))
    rows = {week.start: (week.start, RaskValues(revenue=26, realized_units=2, stock=4))}
    data = AsyncMock(return_value=rows)
    monkeypatch.setattr(LiveRask, "weekly", data)
    binding = SimpleNamespace(
        key="rask-wb", provider="rask-rest-v1-live", scope_id="22/primary", domain="wb"
    )
    report = SimpleNamespace(
        id="one",
        context=SimpleNamespace(
            bindings=[binding], periods=SimpleNamespace(current=week)
        ),
    )
    store = hybrid_archive(tmp_path / "db", "first")
    assert await historical_article(store, report, "wb") == ("X", "Y")
    with pytest.raises(ValueError):
        await historical_article(store, report, "wb", "unknown")
    data.assert_not_called()
    card = await historical_article(store, report, "wb", "X")
    assert card.incomplete == ("wb",) and card.rows[0].stock is None
    assert "1 из 7" in card.warnings[0]
    assert not await latest(store, "one")
    assert card == await latest(store, "one", "article", "wb")
    other = hybrid_archive(tmp_path / "db", "second")
    assert not await latest(other, "one", "article", "wb")


async def test_tool_grounding_and_offline_read(tmp_path, monkeypatch):
    store = hybrid_archive(tmp_path / "db", "first")
    monkeypatch.setattr(store, "status", AsyncMock(return_value=run))
    monkeypatch.setattr(store, "get", AsyncMock(return_value=run))
    items = tuple(
        Product(label="Товар", article="A", channel=k, key="A", revenue=200, units=7)
        for k in ("wb", "ozon")
    )
    c = Catalog(id="v1", report_id="one", captured=datetime.now(UTC), rows=items)
    await save_version(store, "one", "catalog", "", c)
    response = await product_facts(store, "one", "A", None, "product", 4, "predict")
    assert "Уточните" in response.notice
    response = await product_facts(store, "one", "A", "wb", "product", 4, "read")
    msg = ModelRequest(parts=[ToolReturnPart("analyze_products", response)])
    answer, ident = owner_answer([msg], '{"fact_ids":["product-1"]}', enabled=True)
    assert "200" in answer.text and "Wildberries" in answer.text and ident == "one"
    assert (
        await product_facts(store, "one", None, "wb", "channel", 4, "forecast")
    ).notice
    monkeypatch.setenv("RASK_MODE", "live")
    assert "analyze_products" in working_chat_tools(create_runtime()).names


async def test_schedule_window_and_no_implicit_mail(monkeypatch):
    create = AsyncMock(return_value=run)
    deliver = AsyncMock()
    monkeypatch.setattr(
        "src.reports.owners.hybrid.working_report_service",
        lambda *_: SimpleNamespace(create=create),
    )
    monkeypatch.setattr("src.reports.owners.smtp.deliver_working_report", deliver)

    def slot(hour):
        return plan_weekly_report(
            datetime(2026, 12, 7, hour, tzinfo=UTC), WeeklyReportSchedule()
        )

    for hour in (5, 10):
        await working_release(AppSettings(), slot(hour), "test@example.test")
    create.assert_not_called()
    result = await working_release(AppSettings(), slot(8), None)
    assert result["status"] == "ready"
    assert create.await_args.args[0].week_start == date(2026, 11, 30)
    deliver.assert_not_called()


async def test_scheduled_pdf_delivery_reuses_same_version_and_sends_only_once(
    monkeypatch,
):
    from email import policy
    from email.parser import BytesParser

    from scripts.desktop_cases import synthetic
    from src.reports.owners import smtp

    outbox = []

    def submit(settings, recipient, message):
        outbox.append(BytesParser(policy=policy.default).parsebytes(message))
        return smtp.SmtpDelivery("sent", "data", 250)

    with synthetic() as state:
        settings = smtp.SmtpSettings(
            _env_file=None,
            hostname="smtp.example.test",
            login="test",
            api_key="test",
            sender="reports@example.test",
        )
        monkeypatch.setattr(smtp, "SmtpSettings", lambda: settings)
        monkeypatch.setattr(smtp, "_submit", submit)
        monkeypatch.setattr(smtp, "export_report_pdf", lambda _: b"%PDF-checked")
        slot = plan_weekly_report(
            datetime(2026, 12, 7, 8, tzinfo=UTC), WeeklyReportSchedule()
        )
        first = await working_release(AppSettings(), slot, "owner@example.test")
        second = await working_release(AppSettings(), slot, "owner@example.test")
        assert (
            first == second and first["delivery"] == "sent" and state.collections == 1
        )
        assert len(outbox) == 1 and outbox[0].get_body(("html",)) is None
        (attachment,) = outbox[0].iter_attachments()
        assert attachment.get_content_type() == "application/pdf"
        assert attachment.get_payload(decode=True) == b"%PDF-checked"
