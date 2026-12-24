"""Отправка рабочего отчёта через настроенный SMTP с неявным TLS."""

import asyncio
import smtplib
import ssl
from dataclasses import dataclass
from email import policy
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.parser import BytesHeaderParser
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, HttpUrl, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from src.core.config import PROJECT_ROOT
from src.reports.owners.mail import report_message
from src.reports.owners.pdf_exports import export_report_pdf
from src.reports.owners.store import MailOutcome, MailStatus, OwnerReportStore


@dataclass(frozen=True)
class SmtpDelivery:
    status: MailStatus
    stage: str | None = None
    code: int | None = None


def smtp_address(value: str) -> str:
    value = value.strip()
    try:
        address = Address(addr_spec=value)
    except (HeaderParseError, ValueError):
        raise ValueError("Укажите один почтовый адрес без имени получателя.") from None
    if not value.isascii() or not address.username or not address.domain:
        raise ValueError("Укажите один полный почтовый адрес.")
    return address.addr_spec


class SmtpSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SMTP_",
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
        populate_by_name=True,
    )

    hostname: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9.-]*$")
    security: Literal["ssl", "starttls"] = "ssl"
    port: int = Field(default=1127, ge=1, le=65535)
    login: SecretStr = Field(min_length=1)
    api_key: SecretStr = Field(min_length=1)
    sender: str = Field(validation_alias="SMTP_FROM")
    report_base_url: HttpUrl = HttpUrl("http://127.0.0.1:8501/")

    @field_validator("sender")
    @classmethod
    def single_sender(cls, value: str) -> str:
        return smtp_address(value)

    @field_validator("report_base_url")
    @classmethod
    def plain_report_url(cls, value: HttpUrl) -> HttpUrl:
        url = urlsplit(str(value))
        if url.query or url.fragment or url.username is not None:
            raise ValueError(
                "Адрес Streamlit должен быть без параметров и учётных данных."
            )
        if url.scheme != "https" and url.hostname not in {
            "localhost",
            "127.0.0.1",
            "::1",
        }:
            raise ValueError(
                "Для адреса Streamlit вне локальной машины требуется HTTPS."
            )
        return value


def _mail_error(code: int) -> MailOutcome:
    return "retry" if 400 <= code < 500 else "rejected"


def connect_smtp(settings):
    context = ssl.create_default_context()
    if settings.security == "ssl":
        return smtplib.SMTP_SSL(
            settings.hostname, settings.port, timeout=15, context=context
        )
    client = smtplib.SMTP(settings.hostname, settings.port, timeout=15)
    try:
        client.starttls(context=context)
        return client
    except Exception:
        client.close()
        raise


def _submit(settings: SmtpSettings, recipient: str, message: bytes) -> SmtpDelivery:
    client = None
    stage = "connect"
    try:
        client = connect_smtp(settings)
        stage = "auth"
        client.login(
            settings.login.get_secret_value(), settings.api_key.get_secret_value()
        )
        stage = "mail_from"
        code, _ = client.mail(settings.sender)
        if code != 250:
            return SmtpDelivery(_mail_error(code), stage, code)
        stage = "rcpt_to"
        code, _ = client.rcpt(recipient)
        if code not in {250, 251}:
            return SmtpDelivery(_mail_error(code), stage, code)
        stage = "data"
        code, _ = client.data(message)
        return SmtpDelivery("sent" if code == 250 else _mail_error(code), stage, code)
    except smtplib.SMTPResponseException as exc:
        return SmtpDelivery(_mail_error(exc.smtp_code), stage, exc.smtp_code)
    except (ssl.SSLCertVerificationError, smtplib.SMTPNotSupportedError):
        return SmtpDelivery("rejected", stage)
    except OSError:
        return SmtpDelivery("uncertain" if stage == "data" else "retry", stage)
    finally:
        if client is not None:
            client.close()


async def deliver_working_report(
    store: OwnerReportStore,
    report_id: str,
    settings: SmtpSettings,
    recipient: str,
    *,
    retry_rejected: bool = False,
    attachment: bytes | None = None,
) -> SmtpDelivery:
    """Доставить сохранённый рабочий отчёт с защитой от повторной отправки."""
    recipient = smtp_address(recipient)
    report = await store.get(report_id)
    if (
        report is None
        or report.context.mode != "hybrid"
        or report.data_status == "unavailable"
    ):
        raise ValueError(
            "Для отправки нужен готовый рабочий отчёт с доступными данными."
        )

    def check_existing(message: bytes, status: MailStatus) -> None:
        headers = BytesHeaderParser(policy=policy.default).parsebytes(message)
        can_change_sender = retry_rejected and status == "rejected"
        if headers["To"] != recipient or (
            headers["From"] != settings.sender and not can_change_sender
        ):
            raise ValueError(
                "Для этой версии отчёта уже сохранено письмо с другими адресами."
            )
        if status == "retry" and headers.get_content_type() != "multipart/mixed":
            raise ValueError(
                "Для отправки PDF после старого HTML-письма соберите новую версию отчёта."
            )

    claim = await store.claim_mail(
        report_id, check_existing=check_existing, retry_rejected=retry_rejected
    )
    if claim is None:
        message = report_message(
            report,
            sender=settings.sender,
            recipient=recipient,
            base_url=str(settings.report_base_url),
            pdf=attachment or await asyncio.to_thread(export_report_pdf, report),
        )
        claim = await store.claim_mail(
            report_id,
            message,
            check_existing=check_existing,
            retry_rejected=retry_rejected,
        )
    if claim is None:
        raise RuntimeError("Письмо не удалось сохранить перед отправкой.")
    status, payload = claim
    if payload is None:
        return SmtpDelivery(status)
    outcome = await asyncio.to_thread(_submit, settings, recipient, payload)
    await store.finish_mail(report_id, outcome.status)
    return outcome
