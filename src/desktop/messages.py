"""Ввод, карточки беседы и явные операции с вложениями."""

import re
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFileDialog,
    QHeaderView,
    QInputDialog,
    QMessageBox,
    QPlainTextEdit,
    QTableWidget,
    QTableWidgetItem,
)

from src.chat.documents import open_document, save_document
from src.chat.mail import DELIVERY_TEXT, send_document
from src.chat.messages import Message, visible_text
from src.desktop.widgets import button, panel, text
from src.preferences.checks import AI, ONEC, RASK, SMTP
from src.reports.formatting import exact_label


class Editor(QPlainTextEdit):
    submit = Signal()

    def keyPressEvent(self, event):
        if (
            event.key() in (Qt.Key_Return, Qt.Key_Enter)
            and not event.modifiers() & Qt.ShiftModifier
        ):
            if not event.isAutoRepeat():
                self.submit.emit()
            return
        super().keyPressEvent(event)


def welcome(win):
    from src.preferences.setup import DEFAULTS, overview

    values = DEFAULTS | win.profile.values()
    missing = [k for k, v in overview(values).items() if v != "Указаны" and k != SMTP]
    win.feed.addStretch()
    card, b = panel(margin=24)
    b.addWidget(text("Что разберём сегодня?", "title"))
    b.addWidget(
        text(
            "Задайте вопрос или выберите пример. Запрос можно изменить перед отправкой.",
            "hint",
        )
    )
    for value in (
        "Собери сводку за прошлую неделю",
        "Какие каналы сильнее всего повлияли на выручку?",
        "Покажи пять лидеров продаж на WB по количеству",
        "Спрогнозируй продажи WB на четыре недели",
    ):

        def choose(prompt=value):
            win.input.setPlainText(prompt)
            win.input.setFocus()

        b.addWidget(button(value, choose, "flat"))
    if missing:
        b.addWidget(
            text(
                "Осталось настроить · "
                + ", ".join(missing)
                + ". Сохранённые документы доступны без подключения.",
                "warn",
            )
        )
        b.addWidget(button("Подключить источники", lambda: win.settings(missing[0])))
    win.feed.addWidget(card)


def mail(win, message):
    default = getattr(message, "send_to", "") or win.profile.values().get(
        "SMTP_RECIPIENT", ""
    )
    address, ok = QInputDialog.getText(win, "Отправить PDF", "Получатель", text=default)
    if not ok or not address.strip():
        return
    address = address.strip()
    if (
        QMessageBox.question(
            win,
            "Подтверждение отправки",
            f"Отправить документ {message.document_name or 'PDF'}\nна адрес {address}?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        != QMessageBox.Yes
    ):
        return

    async def deliver(task):
        task.progress.emit("Отправляю письмо…")
        status = await send_document(
            win.runtime.settings, message, address, confirmed=True
        )
        return DELIVERY_TEXT.get(status, "Проверьте состояние доставки.")

    win.launch(
        deliver,
        cancellable=False,
        error="Не удалось отправить PDF. Проверьте адрес и настройки почты.",
    )


def save(win, m):
    path, _ = QFileDialog.getSaveFileName(
        win, "Сохранить копию", m.document_name or "Сводка.pdf", "PDF (*.pdf)"
    )
    if path:

        async def copy(task):
            await save_document(win.runtime.settings, m, Path(path))
            return "Копия сохранена."

        win.launch(copy, error="Выберите новое имя PDF и доступную папку.")


def highlight_row(items):
    from src.desktop.plots import number

    widget, layout = panel("actions", True, 0)
    for item in items:
        value = number(item.value)
        if value is None:
            continue
        block, stack = panel("metric", margin=9)
        stack.setSpacing(3)
        stack.addWidget(text(item.label, "hint"))
        positive = item.signed and value > 0
        negative = item.signed and value < 0
        name = "gain" if positive else "loss" if negative else "amount"
        prefix = "+" if positive else ""
        stack.addWidget(text(f"{prefix}{exact_label(value)} {item.unit}", name))
        layout.addWidget(block, 3 if not item.signed else 2)
    return widget


def response(layout, body, message):
    # Скрываем только длинный список фактов, сохраняя заголовок и оговорки.
    if not message.plots and not message.highlights:
        layout.addWidget(text(body, "copy", markdown=True))
        return
    blocks = body.split("\n\n")
    details = None
    if message.plots and len(blocks) > 1 and blocks[1].startswith("- "):
        rows = blocks[1].splitlines()
        if len(rows) > 3 or len(blocks[1]) > 420 or message.highlights:
            skip = 1 if rows[0].startswith("- Выручка за ") else 0
            details = "\n".join(rows[skip:])
            blocks[1] = "\n".join(rows[:skip])
    layout.addWidget(text("\n\n".join(filter(None, blocks)), "copy", markdown=True))
    if message.highlights:
        layout.addWidget(highlight_row(message.highlights))
    if details:
        content = text(details, "copy", markdown=True)
        content.hide()

        def toggle():
            content.setVisible(content.isHidden())
            expand.setText(
                "Показать подробности" if content.isHidden() else "Свернуть подробности"
            )

        expand = button("Показать подробности", toggle, "flat")
        layout.addWidget(expand, 0, Qt.AlignLeft)
        layout.addWidget(content)


def bubble(win, raw):
    from src.desktop.plots import Charts

    m = Message.model_validate(raw)
    user = m.role == "user"
    widget, b = panel("you" if user else "panel")
    b.addWidget(text("Вы" if user else "Сводка", "hint"))
    body = visible_text(m.content) if not user else m.content
    if user:
        b.addWidget(text(body, "copy"))
    else:
        plan = getattr(m, "execution", None) or {}
        if len(plan.get("steps", ())) > 1:
            b.addWidget(
                text(
                    f"Выполнено шагов · {plan['completed']} из {len(plan['steps'])}",
                    "hint",
                )
            )
        response(b, re.sub(r"!\[[^\]]*\]\([^)]*\)", "", body), m)
        messages = win.dialog.messages
        if messages and messages[-1].get("id") == m.id:
            pending = (getattr(m, "dialogue", None) or {}).get("pending")
            if pending == "retry":
                b.addWidget(
                    button(
                        "Продолжить с этого шага", lambda: win.ask("Продолжай"), "flat"
                    ),
                    0,
                    Qt.AlignLeft,
                )
            if (
                getattr(m, "interrupted", False)
                and len(messages) > 1
                and messages[-2].get("role") == "user"
            ):

                def restore_text():
                    if not win.input.toPlainText().strip():
                        win.input.setPlainText(messages[-2]["content"])
                    win.input.setFocus()

                b.addWidget(
                    button("Вернуть вопрос в поле ввода", restore_text, "flat"),
                    0,
                    Qt.AlignLeft,
                )
    if m.evidence and not user:
        labels = dict.fromkeys(
            entry["label"] for entry in m.evidence if "label" in entry
        )
        evidence = text("\n".join(labels), "hint")
        evidence.hide()

        def show_sources():
            evidence.setVisible(evidence.isHidden())
            disclosure.setText(
                "Источники и ограничения"
                if evidence.isHidden()
                else "Свернуть источники"
            )

        disclosure = button("Источники и ограничения", show_sources, "flat")
        b.addWidget(disclosure, 0, Qt.AlignLeft)
        b.addWidget(evidence)
    for warning in m.warnings:
        b.addWidget(text(warning, "warn"))
    if (
        m.failed
        and not getattr(m, "interrupted", False)
        or any(k in body for k in ("подключени", "настройк", "РАСК недоступен"))
    ):
        section = ONEC if "1С" in body else RASK if "РАСК" in body else AI
        b.addWidget(button("Проверить настройки", lambda: win.settings(section)))
    for table in m.tables:
        view = QTableWidget(len(table.rows), len(table.headers))
        view.setEditTriggers(QAbstractItemView.NoEditTriggers)
        view.setHorizontalHeaderLabels(table.headers)
        view.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        for i, row in enumerate(table.rows):
            for j, value in enumerate(row):
                view.setItem(i, j, QTableWidgetItem(value))
        view.setMinimumHeight(190)
        view.resizeRowsToContents()
        b.addWidget(view)
    if m.plots:
        b.addWidget(Charts(m.plots))
    if m.attachment:
        b.addWidget(text(m.document_name or "PDF по сохранённой версии"))
        actions, row = panel("actions", True, 0)
        row.addWidget(
            button(
                "Открыть",
                lambda: win.launch(lambda _: open_document(win.runtime.settings, m)),
                "primary",
            )
        )
        row.addWidget(button("Сохранить как…", lambda: save(win, m)))
        row.addWidget(button("Отправить", lambda: mail(win, m)))
        row.addStretch()
        b.addWidget(actions)
    elif m.product_action and m.product_action.kind == "match":
        b.addWidget(button("Сопоставить с 1С", lambda: win.match(m)))
    win.feed.addWidget(widget)
