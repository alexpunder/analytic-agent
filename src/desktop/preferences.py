"""Настройки текущей установки без вывода сохранённых ключей."""

import asyncio
from pathlib import Path

from PySide6.QtCore import Qt, QTime
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLineEdit,
    QMessageBox,
    QTimeEdit,
    QVBoxLayout,
)

from src.desktop.task import Task
from src.desktop.widgets import button, panel, text
from src.preferences.checks import AI, AI_WARNING, FIELDS, ONEC, SMTP
from src.preferences.documents import (
    BOOKS,
    DOCUMENTS,
    LABELS,
    MAX_BOOK,
    document_status,
)
from src.preferences.schedule import DAYS, schedule_status
from src.preferences.setup import (
    DEFAULTS,
    MASKED,
    SCHEDULE,
    SECTIONS,
    add_document,
    overview,
    probe,
    save_section,
    values_for,
)


class Preferences(QDialog):
    def __init__(self, profile, initial=AI, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Настройки")
        self.profile = profile
        self.task = None
        self.resize(655, 585)
        self.area = QVBoxLayout(self)
        self.area.setContentsMargins(23, 18, 23, 18)
        self.groups = QComboBox()
        self.groups.addItems(SECTIONS)
        self.groups.setCurrentText(initial)
        self.area.addWidget(self.groups)
        self.area.addWidget(
            text(
                "Сохранённые ключи защищены учётной записью Windows. Пустое поле оставляет прежний ключ.",
                "hint",
            )
        )
        self.content = None
        self.status = text("")
        self.area.addWidget(self.status)
        self.area.addWidget(button("Готово", self.accept), 0, Qt.AlignRight)
        self.groups.currentTextChanged.connect(self.render)
        self.render()

    def render(self):
        if self.content:
            self.area.removeWidget(self.content)
            self.content.hide()
            self.content.deleteLater()
        self.content, box = panel()
        self.area.insertWidget(2, self.content, 1)
        self.values = DEFAULTS | self.profile.values()
        self.fields = {}
        section = self.groups.currentText()
        self.status.clear()
        if section == DOCUMENTS:
            box.addWidget(
                text(
                    "Выберите документ для проверки или замены. Копия сохраняется в папке inputs рядом с приложением."
                )
            )
            self.file = QComboBox()
            for field, title in LABELS.items():
                self.file.addItem(title, field)
            box.addWidget(self.file)
            box.addWidget(button("Проверить текущий файл", self.inspect))
            box.addWidget(
                button("Выбрать и заменить после проверки…", self.upload, "primary")
            )
            box.addStretch()
            return
        if section in FIELDS:
            box.addWidget(
                text(
                    "Параметры подключения · " + overview(self.values)[section], "hint"
                )
            )
            form = QFormLayout()
            form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
            box.addLayout(form)
            for key, title in FIELDS[section].items():
                if key == "SMTP_SECURITY":
                    field = QComboBox()
                    field.addItems(["ssl", "starttls"])
                    field.setCurrentText(self.values[key])
                else:
                    field = QLineEdit()
                    if key in MASKED:
                        field.setEchoMode(QLineEdit.Password)
                        if self.values.get(key):
                            field.setPlaceholderText("Сохранён")
                    else:
                        field.setText(self.values.get(key, ""))
                self.fields[key] = field
                form.addRow(title, field)
            if section == AI:
                box.addWidget(text(AI_WARNING, "hint"))
            if section in (ONEC, SMTP):
                box.addWidget(
                    text("При смене адреса сервера введите пароль заново.", "hint")
                )
            if section == ONEC:
                key = "ONEC_ODATA_ARCHIVE_2025"
                self.fields[key] = QCheckBox(
                    "Использовать архив 1С за 2025 год при наличии доступа"
                )
                self.fields[key].setChecked(
                    self.values.get(key, "").lower() in {"true", "1", "yes"}
                )
                box.addWidget(self.fields[key])
                box.addWidget(
                    text(
                        "Только чтение по HTTPS. Для нового подключения доступны отчёты с начала позапрошлого года.",
                        "hint",
                    )
                )
            row = QHBoxLayout()
            box.addLayout(row)
            row.addWidget(button("Проверить подключение", self.check))
            if section == SMTP:
                row.addWidget(button("Тестовое письмо…", lambda: self.check(True)))
        else:
            box.addWidget(text(schedule_status(self.profile.root, self.values)))
            self.enabled = QCheckBox("Готовить еженедельную сводку")
            self.enabled.setChecked(self.values.get("SVODKA_SCHEDULE") == "true")
            box.addWidget(self.enabled)
            self.day = QComboBox()
            self.day.addItems(DAYS)
            self.day.setCurrentIndex(int(self.values["SVODKA_WEEKDAY"]))
            box.addWidget(self.day)
            box.addWidget(text("Время по Москве"))
            self.time = QTimeEdit(QTime.fromString(self.values["SVODKA_TIME"], "HH:mm"))
            self.time.setDisplayFormat("HH:mm")
            self.time.setMaximumTime(QTime(23, 58))
            box.addWidget(self.time)
            self.auto = QCheckBox(
                "Автоматически отправлять PDF на "
                + (self.values.get("SMTP_RECIPIENT") or "адрес из настроек почты")
            )
            self.auto.setChecked(self.values.get("SVODKA_AUTO_SEND") == "true")
            self.enabled.toggled.connect(self.auto.setEnabled)
            self.auto.setEnabled(self.enabled.isChecked())
            box.addWidget(self.auto)
            box.addWidget(
                text(
                    "Требуется вход в Windows под этой учётной записью. Приложение может быть закрыто.",
                    "hint",
                )
            )
        box.addStretch()
        box.addWidget(button("Сохранить настройки", self.save, "primary"))

    def inputs(self):
        if self.groups.currentText() == SCHEDULE:
            return {
                "SVODKA_WEEKDAY": str(self.day.currentIndex()),
                "SVODKA_TIME": self.time.time().toString("HH:mm"),
                "SVODKA_SCHEDULE": str(self.enabled.isChecked()).lower(),
                "SVODKA_AUTO_SEND": str(self.auto.isChecked()).lower(),
            }
        return {
            key: str(w.isChecked()).lower()
            if isinstance(w, QCheckBox)
            else w.currentText()
            if isinstance(w, QComboBox)
            else w.text()
            for key, w in self.fields.items()
        }

    def save(self):
        section = self.groups.currentText()
        data = self.inputs()
        self.run(
            lambda _: asyncio.to_thread(save_section, self.profile, section, data),
            refresh=True,
        )

    def check(self, send=False):
        section = self.groups.currentText()
        values = values_for(self.profile, section, self.inputs())
        if section == AI or send:
            question = (
                AI_WARNING
                if not send
                else f"Отправить тестовое письмо на {values.get('SMTP_RECIPIENT', '')}?"
            )
            if (
                QMessageBox.question(
                    self,
                    "Подтверждение",
                    question,
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No,
                )
                != QMessageBox.Yes
            ):
                return
        self.run(lambda _: probe(section, values, paid=section == AI, test_mail=send))

    def inspect(self):
        field = self.file.currentData()
        self.run(lambda _: asyncio.to_thread(document_status, self.profile, field))

    def upload(self):
        field = self.file.currentData()
        path, _ = QFileDialog.getOpenFileName(
            self, LABELS[field], "", "Документ (*" + Path(BOOKS[field]).suffix + ")"
        )
        if path:

            def store():
                with Path(path).open("rb") as file:
                    return add_document(self.profile, field, file.read(MAX_BOOK + 1))

            self.run(lambda _: asyncio.to_thread(store))

    def run(self, operation, refresh=False):
        if self.task:
            return
        self.refresh = refresh
        self.task = Task(self, operation, cancellable=False)
        self.groups.setEnabled(False)
        self.content.setEnabled(False)
        self.status.setText("Выполняю…")
        self.task.finished.connect(self.finished_task)
        self.task.start()

    def finished_task(self):
        task, self.task = self.task, None
        self.groups.setEnabled(True)
        self.content.setEnabled(True)
        if task.failed:
            self.status.setText(
                "Операция не выполнена. Проверьте поля, доступ к сервису или формат файла."
            )
        else:
            if self.refresh:
                self.render()
            self.status.setText(task.value or "Настройки сохранены.")
        task.deleteLater()

    def done(self, result):
        if not self.task:
            super().done(result)
