"""Формирование письма для отправки отчёта."""

import asyncio
import smtplib
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage
from email.utils import format_datetime
from urllib.parse import urlencode, urlsplit
from uuid import NAMESPACE_URL, uuid5

from src.reports.owners.constants import SectionId
from src.reports.owners.html import (
    DEMO_NOTICE,
    metric_value,
    period_label,
    render_report_html,
)
from src.reports.owners.models import OwnerReport, ReportRunRef, WeekPeriod
from src.reports.owners.pdf import report_pdf_filename
from src.reports.owners.presentation import DATA_STATES, REPORT_QUERY_KEY
from src.reports.owners.store import MailOutcome, MailStatus, OwnerReportStore

SENDER = "reports@analytic-agent.test"
RECIPIENT = "owner@analytic-agent.test"


def _report_url(report_id: str, base_url: str = "http://127.0.0.1:8501/") -> str:
    return f"{base_url}?{urlencode({REPORT_QUERY_KEY: report_id})}"


def _header(
    subject: str,
    message_id: str,
    sender: str = SENDER,
    recipient: str = RECIPIENT,
) -> EmailMessage:
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = sender
    msg["To"] = recipient
    msg["Subject"] = subject
    msg["Date"] = format_datetime(datetime.now(UTC))
    msg["Message-ID"] = f"<{message_id}@{sender.rsplit('@', 1)[1]}>"
    return msg


def report_message(
    report: OwnerReport,
    *,
    sender: str = SENDER,
    recipient: str = RECIPIENT,
    base_url: str = "http://127.0.0.1:8501/",
    pdf: bytes | None = None,
) -> bytes:
    """Сформировать самодостаточное письмо и ссылку на его снимок."""
    period = report.context.periods.current
    report_url = _report_url(report.id, base_url)
    revenue = next(
        (
            series.current
            for section in report.sections
            if section.id == SectionId.SUMMARY
            for series in section.metric_series()
            if series.current.definition_id in {"revenue", "covered_revenue"}
            and series.current.dimension is None
        ),
        None,
    )
    demo = report.context.mode == "mock"
    subject = f"Отчёт руководителя за {period_label(period)}"
    msg = _header(
        f"[Демо] {subject}" if demo else subject, report.id, sender, recipient
    )
    notice = DEMO_NOTICE if demo else "Сохранённый рабочий отчёт."
    link = (
        f"Открыть отчёт в приложении — {report_url}\n"
        if demo
        or urlsplit(report_url).hostname not in ("localhost", "127.0.0.1", "::1")
        else ""
    )
    msg.set_content(
        f"{notice}\n"
        f"{DATA_STATES[report.data_status]}.\n"
        f"Выручка выбранных каналов — {metric_value(revenue)}.\n"
        f"Версия {report.revision}.\n"
        f"{link}",
        cte="quoted-printable",
    )
    if pdf is not None:
        msg.add_attachment(
            pdf,
            maintype="application",
            subtype="pdf",
            filename=report_pdf_filename(report),
        )
    elif demo:
        msg.add_alternative(
            render_report_html(report, report_url),
            subtype="html",
            cte="quoted-printable",
        )
    return msg.as_bytes()
