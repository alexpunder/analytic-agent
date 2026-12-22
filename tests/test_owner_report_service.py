"""OR-004: сохранение, scoped-чтение, повтор и восстановление запуска."""

import asyncio
import sqlite3
from datetime import datetime
from decimal import Decimal
from email import policy
from email.parser import BytesParser

import httpx
import pytest

from src.integrations.marketplaces.native import NativeSourceError
from src.integrations.onec.channels import ChannelService
from src.integrations.onec.config import OneCSettings
from src.integrations.onec.retail import RetailService
from src.integrations.wildberries.config import WBSettings
from src.integrations.wildberries.service import WBService
from src.integrations.wildberries.summary import WBWeeklySummaryService
from src.reports.owners import service as pipeline
from src.reports.owners.inputs import ManualInput
from src.reports.owners.mail import deliver_demo_report
from src.reports.owners.marketplaces import MarketplaceAnalyticsProvider
from src.reports.owners.models import OwnerReportRequest
from src.reports.owners.release import run_demo_release
from src.reports.owners.schedule import WeeklyReportSchedule, plan_weekly_report
from src.reports.owners.store import OwnerReportBusy, OwnerReportStore

REQUEST = OwnerReportRequest(week_start="2026-11-30")


@pytest.fixture
def service_factory(tmp_path, monkeypatch):
    async def no_network(*args, **kwargs):
        pytest.fail("Mock-отчёт обратился к сетевому транспорту")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", no_network)

    def factory(owner="owner", account="account", database="database", **options):
        path = tmp_path / "report.sqlite3"
        wb = WBSettings(
            _env_file=None,
            enabled=True,
            mode="mock",
            account_id=account,
            db_path=path,
            mock_scenario="normal",
        )
        onec = OneCSettings(
            _env_file=None,
            enabled=True,
            mode="mock",
            database_id=database,
            db_path=path,
            mock_scenario="normal",
        )
        return pipeline.OwnerReportService(
            path,
            wb=WBWeeklySummaryService(WBService(wb, owner)),
            retail=RetailService(onec, owner),
            channels=ChannelService(onec, owner),
            **options,
        )

    return factory


@pytest.mark.parametrize("final_status", ["sent", "uncertain"])
def test_mailpit_keeps_mime_between_attempts_and_blocks_duplicates(
    service_factory, monkeypatch, final_status
):
    async def exercise():
        service = service_factory()
        run = await service.create(REQUEST)
        assert run.status == "ready"
        messages = []
        outcomes = iter(("retry", final_status))

        def submit(message):
            messages.append(message)
            return next(outcomes)

        monkeypatch.setattr("src.reports.owners.mail._submit", submit)
        with pytest.raises(ValueError, match="Готовый снимок недоступен"):
            await deliver_demo_report(service_factory(owner="other").store, run.id)
        assert await deliver_demo_report(service.store, run.id) == "retry"
        assert (
            await deliver_demo_report(service_factory().store, run.id) == final_status
        )
        assert await deliver_demo_report(service.store, run.id) == final_status
        assert len(messages) == 2 and messages[0] == messages[1]
        email = BytesParser(policy=policy.default).parsebytes(messages[0])
        assert email["Message-ID"] == f"<{run.id}@analytic-agent.test>"
        assert email["To"] == "owner@analytic-agent.test"
        plain = email.get_body(("plain",)).get_content()
        assert "Выручка выбранных каналов — —" not in plain
        url = f"http://127.0.0.1:8501/?owner_report={run.id}"
        assert url in plain
        html = email.get_body(("html",)).get_content()
        assert html.count("<section") == 7
        assert "Демонстрационные данные" in html and f'href="{url}"' in html
        assert not tuple(email.iter_attachments())

    asyncio.run(exercise())


def test_scheduled_demo_sends_one_delay_and_then_one_archived_report(
    service_factory, monkeypatch
):
    async def exercise():
        service = service_factory()
        preliminary = await service.create(
            REQUEST.model_copy(update={"include_yoy": False})
        )
        assert preliminary.status == "ready"
        messages = []
        replies = iter(("retry", "sent", "sent"))

        def send(message):
            messages.append(message)
            return next(replies)

        monkeypatch.setattr("src.reports.owners.mail._submit", send)
        calendar = WeeklyReportSchedule()
        before, due, late = (
            plan_weekly_report(
                datetime.fromisoformat(f"2026-12-07T{clock}:00+03:00"), calendar
            )
            for clock in ("10:27", "10:28", "12:00")
        )
        assert (
            await run_demo_release(service, before, pending_costs=False)
        ).status == "waiting"
        assert (
            await run_demo_release(service, due, pending_costs=True)
        ).status == "awaiting_inputs"
        assert not messages
        delay = await run_demo_release(service, late, pending_costs=True)
        assert delay.status == "awaiting_inputs" and delay.delay_delivery == "retry"
        released = await run_demo_release(service_factory(), late, pending_costs=False)
        assert released.status == "ready" and released.report_delivery == "sent"
        assert released.delay_delivery == "sent"
        assert released.report_id == (await service.create(REQUEST)).id
        assert released.report_id != preliminary.id
        assert await run_demo_release(service, late, pending_costs=False) == released
        assert len(messages) == 3 and messages[0] == messages[1]
        delay_mail, report_mail = [
            BytesParser(policy=policy.default).parsebytes(mail) for mail in messages[1:]
        ]
        assert "Задержка" in delay_mail["Subject"]
        notice = delay_mail.get_body().get_content()
        assert "себестоимости" in notice and f"?owner_report={preliminary.id}" in notice
        assert (
            f"?owner_report={released.report_id}"
            in report_mail.get_body(("html",)).get_content()
        )

    asyncio.run(exercise())


def test_smtp_failure_does_not_mark_a_ready_snapshot_late(service_factory, monkeypatch):
    async def exercise():
        service = service_factory()
        calendar = WeeklyReportSchedule()
        due = plan_weekly_report(
            datetime.fromisoformat("2026-12-07T10:28:00+03:00"), calendar
        )
        late = plan_weekly_report(
            datetime.fromisoformat("2026-12-07T12:01:00+03:00"), calendar
        )
        messages = []

        def send(message):
            messages.append(message)
            return "retry" if len(messages) == 1 else "sent"

        monkeypatch.setattr("src.reports.owners.mail._submit", send)
        first = await run_demo_release(service, due, pending_costs=False)
        assert first.status == "ready" and first.report_delivery == "retry"

        async def repeated_build(*args):
            pytest.fail("Повтор SMTP не должен собирать готовый отчёт")

        restarted = service_factory()
        monkeypatch.setattr(restarted, "create", repeated_build)
        second = await run_demo_release(restarted, late, pending_costs=False)
        assert second.report_id == first.report_id and second.report_delivery == "sent"
        assert second.delay_delivery is None and messages == [messages[0], messages[0]]

    asyncio.run(exercise())


def test_import_manual_labor_is_scoped_idempotent_and_offline(
    service_factory, monkeypatch
):
    async def exercise():
        service = service_factory()
        base = await service.create(REQUEST)
        original = await service.store.get_inputs(base.id)
        current = next(
            row.data
            for row in original.labor
            if row.data.period == original.context.periods.current
        )
        changed = current.rows[0].model_copy(update={"hours": Decimal(0)})
        manual = ManualInput(
            version="owners-manual-v1",
            data_kind="synthetic",
            calculator_version="example",
            labor=(current.model_copy(update={"rows": (changed, *current.rows[1:])}),),
        )

        def unexpected(*args, **kwargs):
            pytest.fail("Ручной вход заново загружает источники")

        monkeypatch.setattr(pipeline, "load_demo_inputs", unexpected)
        run = await service.import_manual(base.id, manual)
        assert (run.status, run.revision, run.parent_id) == ("ready", 2, base.id)
        assert await service.import_manual(base.id, manual) == run
        with pytest.raises(ValueError, match="недоступен"):
            await service_factory(owner="other").import_manual(base.id, manual)
        report = await service_factory().get(run.id)
        stored = await service.store.get_inputs(run.id)
        assert stored.manual.data == manual
        assert stored.manual.source.snapshot_id == manual.snapshot_id()
        production = next(
            s.payload for s in report.sections if s.id == "production_products"
        )
        hours = next(s for s in production.series if s.current.definition_id == "hours")
        assert hours.current.value == sum(r.hours for r in current.rows[1:])
        assert any(ref.startswith("manual-") for ref in hours.current.source_refs)
        assert await service.store.get_inputs(base.id) == original

    asyncio.run(exercise())


def test_cost_cards_and_profit_survive_a_saved_revision(service_factory):
    async def exercise():
        service = service_factory()
        base = await service.create(REQUEST)
        document = {
            "version": "owners-manual-v1",
            "data_kind": "synthetic",
            "calculator_version": "calculator-example-1",
            "cards": [
                {
                    "id": "article-a",
                    "valid": {"start": "2026-12-01", "end": "2026-12-31"},
                    "materials": "42.005",
                    "box": "8",
                    "direct_labor": "50",
                },
                {
                    "id": "article-a",
                    "valid": {"start": "2026-11-01", "end": "2026-11-30"},
                    "materials": "22",
                    "box": "8",
                    "direct_labor": "50",
                },
            ],
            "sku_links": [{"domain": "ozon", "sku": "demo-a", "card_id": "article-a"}],
            "realization": [
                {
                    "domain": "ozon",
                    "period": {"start": "2026-11-30", "end": "2026-12-06"},
                    "rows": [
                        {
                            "id": "sale",
                            "event_id": "2026-11-30:oz-sale",
                            "sku": "demo-a",
                            "date": "2026-12-01",
                            "kind": "sale",
                            "quantity": "4",
                            "revenue": "1600",
                        },
                        {
                            "id": "return",
                            "event_id": "2026-11-30:oz-return",
                            "sku": "demo-a",
                            "date": "2026-12-05",
                            "original_sale_date": "2026-11-30",
                            "kind": "return",
                            "quantity": "1",
                            "revenue": "400",
                        },
                    ],
                }
            ],
            "profit_expenses": [
                {
                    "domain": "ozon",
                    "period": {"start": "2026-11-30", "end": "2026-12-06"},
                    "ledger_version": "example-ledger-1",
                    "complete": True,
                    "rows": [
                        {"id": "c", "category": "commission", "amount": "120"},
                        {"id": "l", "category": "logistics", "amount": "30"},
                        {"id": "a", "category": "advertising", "amount": "20"},
                        {"id": "t", "category": "seller_tax", "amount": "10"},
                        {"id": "o", "category": "other", "amount": "0"},
                        {"id": "refund-c", "category": "commission", "amount": "-5"},
                    ],
                }
            ],
        }

        async def import_metrics():
            result = await service.import_manual(
                base.id, ManualInput.model_validate(document)
            )
            assert result.status == "ready"
            report = await service_factory().get(result.id)
            economics = next(s for s in report.sections if s.id == "channel_economics")
            ozon = next(row for row in economics.payload.rows if row.channel == "ozon")
            return {row.current.definition_id: row for row in ozon.series}

        rows = await import_metrics()
        assert rows["cost"].current.value == Decimal("320.02")
        assert rows["gross_margin"].current.value == Decimal("879.98")
        assert rows["operating_profit"].current.value == Decimal("704.98")
        assert rows["cost"].previous.reason == "manual_realization_missing"
        assert any(
            ref.startswith("manual-")
            for ref in rows["operating_profit"].current.source_refs
        )

        ledger = document["profit_expenses"][0]
        ledger["complete"] = False
        rows = await import_metrics()
        assert rows["gross_margin"].current.value == Decimal("879.98")
        assert rows["operating_profit"].current.reason == "profit_expenses_incomplete"
        ledger["rows"].append(dict(ledger["rows"][0], category="advertising"))
        with pytest.raises(ValueError, match="manual.profit_operations"):
            ManualInput.model_validate(document)
        ledger["rows"].pop()

        realization = document["realization"][0]["rows"]
        realization[0]["sku"] = "unmapped"
        rows = await import_metrics()
        assert rows["cost"].current.reason == "cost_card_missing"
        assert rows["operating_profit"].current.value is None
        realization[0]["sku"] = "demo-a"
        realization.pop()
        assert (await import_metrics())[
            "cost"
        ].current.reason == "cost_event_coverage_mismatch"

    asyncio.run(exercise())


@pytest.mark.parametrize("profile", ["normalized_stub", "native_analytics_mock"])
def test_snapshot_revision_and_offline_read(service_factory, monkeypatch, profile):
    loader = pipeline.load_demo_inputs
    builder = pipeline.build_owner_report

    async def exercise():
        service = service_factory(marketplace_profile=profile)
        assert await service.get("missing") is None
        assert not service.store.path.exists()
        run = await service.create(REQUEST)
        assert (run.status, run.data_status, run.revision) == ("ready", "partial", 1)
        assert run.started_at <= run.inputs_at <= run.finished_at
        snapshot = await service.get(run.id)
        bundle = await service.store.get_inputs(run.id)
        assert snapshot.context == bundle.context
        assert len(snapshot.sections) == 7
        assert snapshot.business_verified is False
        assert any(
            row.data and row.data.financial_input for row in bundle.channels
        ) == (profile == "native_analytics_mock")

        def unexpected(*args, **kwargs):
            pytest.fail("Сохранённая версия повторно запускает сборку или источники")

        monkeypatch.setattr(pipeline, "load_demo_inputs", unexpected)
        monkeypatch.setattr(pipeline, "build_owner_report", unexpected)
        reopened = service_factory(marketplace_profile=profile)
        assert await reopened.get(run.id) == snapshot
        assert await reopened.create(REQUEST) == run
        for scope in ({"owner": "other"}, {"account": "other"}, {"database": "other"}):
            foreign = service_factory(**scope)
            assert await foreign.status(run.id) is None
            assert await foreign.get(run.id) is None
            assert await foreign.store.get_inputs(run.id) is None
            with pytest.raises(ValueError, match="недоступен"):
                await foreign.refresh(run.id)
        live = OwnerReportStore(
            service.store.path,
            owner_id="owner",
            wb_account="account",
            onec_database="database",
            mode="live",
        )
        assert await live.get(run.id) is None

        monkeypatch.setattr(pipeline, "load_demo_inputs", loader)
        monkeypatch.setattr(pipeline, "build_owner_report", builder)
        revision = await reopened.refresh(run.id)
        assert (revision.status, revision.revision, revision.parent_id) == (
            "ready",
            2,
            run.id,
        )
        updated = await reopened.get(revision.id)
        assert updated.sources != snapshot.sources
        assert await reopened.get(run.id) == snapshot

        monkeypatch.setattr(pipeline, "load_demo_inputs", unexpected)
        assert await reopened.refresh(run.id) == revision
        assert await reopened.create(REQUEST) == run

    asyncio.run(exercise())


def test_retry_reuses_checkpoint_without_publishing_failed_sections(
    service_factory, monkeypatch
):
    builder = pipeline.build_owner_report

    def fail_build(*args, **kwargs):
        raise RuntimeError("sensitive source details")

    async def exercise():
        service = service_factory()
        monkeypatch.setattr(pipeline, "build_owner_report", fail_build)
        first = await service.create(REQUEST)
        assert first.error == "assembly_failed"
        assert "sensitive" not in first.model_dump_json()
        assert await service.get(first.id) is None
        stored = await service.store.get_inputs(first.id)
        assert stored is not None

        def unexpected(*args, **kwargs):
            pytest.fail("Повтор должен использовать входы контрольной точки")

        monkeypatch.setattr(pipeline, "load_demo_inputs", unexpected)
        monkeypatch.setattr(pipeline, "build_owner_report", builder)
        retry = await service_factory().create(REQUEST)
        assert (retry.id, retry.attempt, retry.status) == (first.id, 2, "ready")
        assert retry.inputs_at == first.inputs_at
        assert await service.store.get_inputs(first.id) == stored
        with sqlite3.connect(service.store.path) as db:
            assert db.execute("SELECT COUNT(*) FROM owners_report_runs").fetchone() == (
                1,
            )
            assert db.execute(
                "SELECT COUNT(*) FROM owners_report_sections"
            ).fetchone() == (7,)

    asyncio.run(exercise())


def test_database_claim_concurrency_and_interruption(service_factory, monkeypatch):
    async def exercise():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def hold(*args, **kwargs):
            entered.set()
            await release.wait()
            raise RuntimeError("Worker no longer owns the run")

        monkeypatch.setattr(pipeline, "load_demo_inputs", hold)
        service = service_factory()
        other = service_factory()
        task = asyncio.create_task(service.create(REQUEST))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            running = await other.create(REQUEST)
            assert running.status == "running"
            different = OwnerReportRequest(week_start="2026-11-30", include_yoy=False)
            with pytest.raises(OwnerReportBusy):
                await other.create(different)
            with sqlite3.connect(service.store.path) as db:
                db.execute(
                    "UPDATE owners_report_runs SET deadline=? WHERE id=?",
                    ("2026-12-01T12:00:00+00:00", running.id),
                )
            interrupted = await other.status(running.id)
            assert (interrupted.status, interrupted.error) == ("failed", "interrupted")
            assert await other.get(running.id) is None
            second = await other.store.claim(service._context(REQUEST), parent=None)
            assert second.acquired and second.run.attempt == 2
        finally:
            release.set()
            await task
        assert (await other.status(running.id)).status == "running"

    asyncio.run(exercise())


def test_concurrent_first_open_claims_one_run(service_factory):
    async def exercise():
        service = service_factory()
        context = service._context(REQUEST)
        claims = await asyncio.gather(
            *(service_factory().store.claim(context, parent=None) for _ in range(4))
        )
        assert sum(claim.acquired for claim in claims) == 1
        assert len({claim.run.id for claim in claims}) == 1

    asyncio.run(exercise())


def test_collection_budget_leaves_no_ready_result(service_factory, monkeypatch):
    async def hang(*args, **kwargs):
        await asyncio.Event().wait()

    async def exercise():
        service = service_factory(timeout_seconds=1)
        monkeypatch.setattr(pipeline, "load_demo_inputs", hang)
        run = await service.create(REQUEST)
        assert (run.status, run.error, run.inputs_at) == ("failed", "timeout", None)
        assert await service.get(run.id) is None

    asyncio.run(exercise())


def test_source_error_keeps_independent_sections(service_factory, monkeypatch):
    load = MarketplaceAnalyticsProvider.load

    async def fail_one_source(self, context):
        if self.domain == "ozon":
            raise NativeSourceError("private diagnostic detail")
        return await load(self, context)

    async def exercise():
        service = service_factory(marketplace_profile="native_analytics_mock")
        monkeypatch.setattr(MarketplaceAnalyticsProvider, "load", fail_one_source)
        run = await service.create(REQUEST)
        assert (run.status, run.data_status) == ("ready", "partial")
        report = await service.get(run.id)
        ozon = [src for src in report.sources if src.binding_key == "ozon_analytics"]
        assert len(ozon) == 3 and all(src.data_status == "unavailable" for src in ozon)
        assert any(
            src.binding_key == "retail" and src.data_status == "complete"
            for src in report.sources
        )
        assert "private diagnostic detail" not in report.model_dump_json()

    asyncio.run(exercise())
