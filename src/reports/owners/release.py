"""Один тик выпуска и доставки полного синтетического отчёта."""

from typing import Literal

from src.reports.owners.base import Contract
from src.reports.owners.mail import deliver_demo_delay, deliver_demo_report
from src.reports.owners.mock import load_fixture
from src.reports.owners.models import OwnerReportRequest
from src.reports.owners.schedule import WeeklyReportSlot
from src.reports.owners.service import OwnerReportService
from src.reports.owners.store import MailStatus, OwnerReportBusy, OwnerReportRun


class DemoReleaseResult(Contract):
    slot: WeeklyReportSlot
    status: Literal[
        "waiting", "unsupported_week", "awaiting_inputs", "running", "failed", "ready"
    ]
    report_id: str | None = None
    issue: str | None = None
    report_delivery: MailStatus | None = None
    delay_delivery: MailStatus | None = None


def _ready(run: OwnerReportRun | None) -> bool:
    return (
        run is not None and run.status == "ready" and run.data_status != "unavailable"
    )


async def run_demo_release(
    service: OwnerReportService,
    slot: WeeklyReportSlot,
    *,
    pending_costs: bool,
) -> DemoReleaseResult:
    """Выпустить отчёт за закрытую demo-неделю и обновить журнал доставки.

    pending_costs моделирует задержку синтетического источника себестоимости.
    После дедлайна доставка уведомления и сбор доступного отчёта независимы.
    """
    period = slot.period
    if period.start != load_fixture().anchor:
        return DemoReleaseResult(slot=slot, status="unsupported_week")
    if slot.phase == "waiting":
        return DemoReleaseResult(slot=slot, status="waiting")

    request = OwnerReportRequest(week_start=period.start)
    run = await service.primary_run(request)
    issue = (
        "Демонстрационный источник себестоимости за неделю ещё не предоставлен."
        if pending_costs
        else "К сроку в архиве ещё не было готового выпуска."
    )
    delay = None
    if slot.phase == "late":
        if _ready(run):
            delay = await deliver_demo_delay(service.store, period)
        else:
            previous = await service.store.latest_full_demo_run(period.start)
            delay = await deliver_demo_delay(service.store, period, issue, previous)

    if not _ready(run):
        if pending_costs:
            return DemoReleaseResult(
                slot=slot, status="awaiting_inputs", issue=issue, delay_delivery=delay
            )
        try:
            run = await service.create(request)
        except OwnerReportBusy:
            return DemoReleaseResult(
                slot=slot,
                status="running",
                issue="other_report_running",
                delay_delivery=delay,
            )

    if run is None or not _ready(run):
        status = "running" if run and run.status == "running" else "failed"
        return DemoReleaseResult(
            slot=slot,
            status=status,
            issue=run.error if run else "snapshot_unavailable",
            delay_delivery=delay,
        )
    delivery = await deliver_demo_report(service.store, run.id)
    return DemoReleaseResult(
        slot=slot,
        status="ready",
        report_id=run.id,
        report_delivery=delivery,
        delay_delivery=delay,
    )
