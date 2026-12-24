"""Формирование письма для отправки отчёта."""

from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage
from email.utils import format_datetime

from src.reports.owners.constants import SectionId
from src.reports.owners.labels import metric_value, period_label
from src.reports.owners.models import OwnerReport
from src.reports.owners.pdf import report_pdf_filename
from src.reports.owners.presentation import DATA_STATES


def _header(
    subject: str,
    message_id: str,
    sender: str,
    recipient: str,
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
    sender: str,
    recipient: str,
    pdf: bytes,
) -> bytes:
    """Создать текстовое письмо с вложенным отчётом."""
    period = report.context.periods.current
    revenue = next(
        (
            series.current
            for section in report.sections
            if section.id == SectionId.SUMMARY
            for series in section.metric_series()
            if series.current.definition_id in {"revenue", "covered_revenue"}
            and series.current.dimension is None
            and series.current.value is not None
        ),
        None,
    )
    if not pdf.startswith(b"%PDF-"):
        raise ValueError("Для отправки требуется PDF")
    msg = _header(
        f"Отчёт руководителя за {period_label(period)}", report.id, sender, recipient
    )
    msg.set_content(
        "Сохранённый рабочий отчёт.\n"
        f"{DATA_STATES[report.data_status]}.\n"
        f"Выручка выбранных каналов — {metric_value(revenue)}.\n"
        f"Версия {report.revision}.\n",
        cte="quoted-printable",
    )
    msg.add_attachment(
        pdf, maintype="application", subtype="pdf", filename=report_pdf_filename(report)
    )
    return msg.as_bytes()
