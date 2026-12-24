"""Явное подтверждение доставки. У модели нет операции отправки."""

import asyncio
import hashlib
import re

from src.chat.documents import document_path
from src.chat.messages import Message
from src.reports.owners.hybrid import hybrid_archive
from src.reports.owners.mail import _header
from src.reports.owners.smtp import (
    SmtpSettings,
    _submit,
    deliver_working_report,
    smtp_address,
)


def mail_request(prompt, dialog):
    if not re.search(
        r"\b(?:отправь|пришли|перешли|вышли|отправить|отослать)\b", prompt, re.I
    ):
        return None
    if re.search(
        r"\bне\s+(?:отправ|присыл|перешл|пришл)", prompt, re.I
    ) or not re.search("почт|e-?mail|@", prompt, re.I):
        return None
    from src.tools.calendar import PeriodIssue, parse_period

    try:
        requested = parse_period(re.sub(r"\S+@\S+", "", prompt))
    except PeriodIssue as exc:
        return Message(role="assistant", content=str(exc))
    reference = next(
        (
            m
            for m in reversed(dialog.messages)
            if m.get("attachment")
            and m.get("owner_report_id")
            and (
                not requested
                or f"_{requested.start}_{requested.end}_"
                in (m.get("document_name") or "")
            )
            and (not re.search("сводк", prompt, re.I) or not m.get("product_action"))
            and (not re.search("товарн", prompt, re.I) or m.get("product_action"))
        ),
        None,
    )
    if not reference:
        return Message(role="assistant", content="Сначала получите PDF в этом диалоге.")
    addresses = re.findall(r"[^\s<>]+@[^\s<>]+", prompt)
    if len(addresses) > 1:
        return Message(role="assistant", content="Укажите одного получателя.")
    return Message(
        role="assistant",
        content="Проверьте документ и подтвердите отправку.",
        attachment=True,
        owner_report_id=reference["owner_report_id"],
        document_name=reference.get("document_name"),
        product_action=reference.get("product_action"),
        send_to=addresses[0].rstrip(".,") if addresses else "",
    )


async def send_document(app, message, recipient, *, confirmed=False, settings=None):
    if not confirmed:
        raise ValueError("Подтвердите адрес и документ.")
    recipient = smtp_address(recipient)
    settings = settings or SmtpSettings()
    store = hybrid_archive(app.resolve_path(app.owner_reports_db_path), app.owner_id)
    path = await document_path(app, message)
    if not message.product_action:
        result = await deliver_working_report(
            store,
            message.owner_report_id,
            settings,
            recipient,
            attachment=path.read_bytes(),
            retry_rejected=True,
        )
        return result.status
    # Для разных отборов одного отчёта нужны независимые статусы отправки.
    key = hashlib.sha256(f"{path.parent.name}/{recipient}".encode()).hexdigest()
    mail = _header("Товарный отчёт", key, settings.sender, recipient)
    mail.set_content(
        "Во вложении товарный отчёт. Период и ограничения приведены в PDF."
    )
    mail.add_attachment(
        path.read_bytes(), maintype="application", subtype="pdf", filename=path.name
    )
    async with store._connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        await db.execute(
            "CREATE TABLE IF NOT EXISTS product_mail(id TEXT PRIMARY KEY,status TEXT NOT NULL)"
        )
        previous = await (
            await db.execute("SELECT status FROM product_mail WHERE id=?", (key,))
        ).fetchone()
        if previous and previous[0] not in ("retry", "rejected"):
            return previous[0]
        await db.execute(
            "INSERT OR REPLACE INTO product_mail VALUES (?,'sending')", (key,)
        )
        await db.commit()
    result = await asyncio.to_thread(_submit, settings, recipient, mail.as_bytes())
    async with store._connect() as db:
        await db.execute(
            "UPDATE product_mail SET status=? WHERE id=?", (result.status, key)
        )
        await db.commit()
    return result.status


DELIVERY_TEXT = {
    "sent": "Почтовый сервер принял письмо.",
    "sending": "Письмо уже отправляется.",
    "uncertain": "Статус неизвестен. Проверьте доставку перед повтором.",
    "retry": "Сервис недоступен. Повторите отправку позже.",
    "rejected": "Почтовый сервер отклонил письмо. Проверьте настройки и адрес.",
}
