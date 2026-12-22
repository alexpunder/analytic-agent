"""Локальная доставка сохранённого mock-отчёта в Mailpit."""

import asyncio
import smtplib
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path

from src.reports.owners.constants import SectionId
from src.reports.owners.models import OwnerReport
from src.reports.owners.pdf import (
    DEMO_NOTICE,
    metric_value,
    period_label,
    render_report_pdf,
)
from src.reports.owners.presentation import DATA_STATES
from src.reports.owners.store import MailStatus, OwnerReportStore

SENDER = "reports@analytic-agent.test"
RECIPIENT = "owner@analytic-agent.test"


def _message(report: OwnerReport, pdf: bytes) -> bytes:
    period = report.context.periods.current
    revenue = next(
        (
            series.current
            for section in report.sections
            if section.id == SectionId.SUMMARY
            for series in section.metric_series()
            if series.current.definition_id == "revenue"
            and series.current.dimension is None
        ),
        None,
    )
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = SENDER
    msg["To"] = RECIPIENT
    msg["Subject"] = f"[Демо] Отчёт руководителя за {period_label(period)}"
    msg["Date"] = format_datetime(datetime.now(UTC))
    msg["Message-ID"] = f"<{report.id}@analytic-agent.test>"
    msg.set_content(
        f"{DEMO_NOTICE}\n"
        f"{DATA_STATES[report.data_status]}.\n"
        f"Выручка выбранных каналов — {metric_value(revenue)}.\n"
        f"Во вложении семь разделов отчёта. Версия {report.revision}.\n"
        f"ID снимка {report.id}.\n"
    )
    msg.add_attachment(
        pdf,
        maintype="application",
        subtype="pdf",
        filename=f"report-{period.start}.pdf",
    )
    return msg.as_bytes()


def _submit(message: bytes) -> MailStatus:
    try:
        smtp = smtplib.SMTP("127.0.0.1", 1025, timeout=10)
    except smtplib.SMTPResponseException as exc:
        return "retry" if 400 <= exc.smtp_code < 500 else "rejected"
    except OSError:
        return "retry"
    try:
        smtp.sendmail(SENDER, [RECIPIENT], message)
    except smtplib.SMTPRecipientsRefused as exc:
        code, _ = exc.recipients[RECIPIENT]
        return "retry" if 400 <= code < 500 else "rejected"
    except smtplib.SMTPResponseException as exc:
        return "retry" if 400 <= exc.smtp_code < 500 else "rejected"
    except OSError:
        # Соединение могло пропасть после приёма DATA. Повтор мог бы создать дубликат.
        return "uncertain"
    else:
        return "sent"
    finally:
        smtp.close()


async def deliver_demo_report(
    store: OwnerReportStore, report_id: str, browser: Path | None
) -> MailStatus:
    """Доставить сохранённый mock-снимок в localhost Mailpit.

    Browser нужен для первого письма. Повтор после временного сбоя использует
    ранее сохранённое MIME. Финальный или неопределённый статус блокирует
    повторную отправку того же снимка.
    """
    claim = await store.claim_mail(report_id)
    if claim is None:
        report = await store.get(report_id)
        if report is None or report.context.mode != "mock" or report.status != "ready":
            raise ValueError("Mailpit принимает только готовый демонстрационный отчёт")
        if browser is None:
            raise ValueError("Для первой отправки укажите --browser")
        pdf = await asyncio.to_thread(render_report_pdf, report, browser)
        claim = await store.claim_mail(report_id, _message(report, pdf))
    if claim is None:
        raise RuntimeError("Письмо не удалось сохранить перед отправкой")
    status, message = claim
    if message is None:
        return status
    status = await asyncio.to_thread(_submit, message)
    await store.finish_mail(report_id, status)
    return status
