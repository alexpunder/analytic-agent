"""Главное окно Windows. Только локальные действия до явного запроса."""

import asyncio
import os
import sys

from PySide6.QtCore import QByteArray, Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QInputDialog,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QScrollArea,
    QWidget,
)

from src.agent.runtime import create_runtime
from src.chat.actions import archive, discuss, label
from src.chat.history import delete_dialog, open_dialog, rename_dialog
from src.chat.messages import new_dialog
from src.chat.turn import Chat, recover_interrupted
from src.desktop.messages import Editor, bubble, welcome
from src.desktop.progress import Activity
from src.desktop.task import Task
from src.desktop.widgets import STYLE, button, icon, panel, text
from src.preferences.checks import AI
from src.preferences.profile import Profile, atomic_write


class Window(QMainWindow):
    def __init__(self, profile=None):
        super().__init__()
        self.profile = profile or Profile()
        self.runtime = create_runtime()
        self.task = None
        self.closing = False
        self.dialog = new_dialog()
        self.geometry_path = self.profile.root / "config/window.bin"
        self.setWindowTitle("Сводка")
        self.setWindowIcon(icon())
        self.setMinimumSize(780, 530)
        screen = self.screen().availableGeometry()
        self.resize(min(1150, screen.width()), min(790, screen.height()))
        if self.geometry_path.is_file():
            self.restoreGeometry(QByteArray(self.geometry_path.read_bytes()))
        root, layout = panel("paper", True, 0)
        layout.setSpacing(0)
        self.setCentralWidget(root)
        self.rail, side = panel("rail", margin=16)
        self.rail.setFixedWidth(238)
        layout.addWidget(self.rail)
        side.addWidget(text("Сводка", "brand"))
        side.addSpacing(15)
        side.addWidget(button("＋   Новый диалог", self.new, "primary"))
        side.addWidget(button("Сводки", self.summaries))
        side.addSpacing(15)
        side.addWidget(text("НЕДАВНИЕ ДИАЛОГИ", "hint"))
        self.history = QListWidget()
        self.history.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.history.itemClicked.connect(self.select)
        self.history.itemActivated.connect(self.select)
        side.addWidget(self.history, 1)
        side.addWidget(button("Открыть из архива", self.saved, "flat"))
        side.addWidget(button("Настройки", self.settings, "flat"))
        main, area = panel("paper", margin=22)
        layout.addWidget(main, 1)
        self.head, top = panel("paper", True, 0)
        self.title = text("Чат", "title")
        top.addWidget(self.title, 1)
        self.rename = button("Переименовать", self.rename_chat)
        self.remove = button("Удалить", self.delete_chat)
        top.addWidget(self.rename)
        top.addWidget(self.remove)
        area.addWidget(self.head)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        area.addWidget(self.scroll, 1)
        self.status = text("", "hint")
        area.addWidget(self.status)
        self.activity = Activity()
        area.addWidget(self.activity)
        self.compose(area)
        self.render()

    def compose(self, area):
        self.editor, row = panel("paper", True, 0)
        self.input = Editor()
        self.input.setPlaceholderText(
            "Напишите сообщение…    Shift + Enter для переноса"
        )
        self.input.setFixedHeight(72)
        self.input.submit.connect(self.submit)
        row.addWidget(self.input, 1)
        self.send = button("Отправить", self.submit, "primary")
        self.stop = button("Остановить", self.cancel)
        self.stop.hide()
        row.addWidget(self.send)
        row.addWidget(self.stop)
        area.addWidget(self.editor)

    def submit(self):
        if self.task or not (value := self.input.toPlainText().strip()):
            return
        self.input.clear()
        self.ask(value)

    def reset(self, title, chat=True):
        self.title.setText(title if len(title) < 44 else title[:41] + "…")
        self.title.setToolTip(title)
        self.status.clear()
        for w in (self.rename, self.remove):
            w.setVisible(chat and bool(self.dialog.messages))
        self.editor.setVisible(chat)
        body, self.feed = panel("paper", margin=4)
        self.scroll.setWidget(body)
        self.history.clear()
        for item in asyncio.run(self.runtime.memory.list_conversations()):
            entry = QListWidgetItem(item.title)
            entry.setToolTip(item.title)
            entry.setData(Qt.UserRole, item.id)
            self.history.addItem(entry)
            if chat and item.id == self.dialog.id:
                self.history.setCurrentItem(entry)

    def render(self):
        self.reset(self.dialog.title if self.dialog.messages else "Чат")
        if not self.dialog.messages:
            welcome(self)
        for raw in self.dialog.messages:
            bubble(self, raw)
        self.feed.addStretch()
        self.input.setFocus()
        QTimer.singleShot(0, self.show_answer)

    def show_answer(self):
        if (
            self.dialog.messages
            and self.dialog.messages[-1].get("plots")
            and self.feed.count() >= 2
        ):
            message = self.feed.itemAt(self.feed.count() - 2).widget()
            if message:
                self.scroll.verticalScrollBar().setValue(message.y())
                return
        self.bottom()

    def bottom(self):
        bar = self.scroll.verticalScrollBar()
        bar.setValue(bar.maximum())

    def new(self):
        self.dialog = new_dialog()
        self.render()

    def select(self, item):
        if self.task:
            return
        try:
            self.dialog = asyncio.run(
                open_dialog(self.runtime.memory, item.data(Qt.UserRole))
            )
            self.render()
        except Exception:
            self.status.setText("Не удалось открыть выбранный диалог.")

    def rename_chat(self):
        title, ok = QInputDialog.getText(
            self, "Переименование", "Название", text=self.dialog.title
        )
        if ok and 0 < len(title.strip()) <= 200:
            asyncio.run(rename_dialog(self.runtime.memory, self.dialog, title))
            self.render()

    def delete_chat(self):
        if (
            QMessageBox.question(
                self,
                "Удаление",
                "Удалить беседу? Отчёты останутся в архиве.",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            == QMessageBox.Yes
        ):
            asyncio.run(
                delete_dialog(self.runtime.memory, self.dialog.id, confirmed=True)
            )
            self.new()

    def saved(self):
        runs = asyncio.run(archive(self.runtime.settings).recent_ready())
        if not runs:
            self.status.setText("В архиве ещё нет сводок.")
            return
        labels = [f"{n + 1}. {label(r)}" for n, r in enumerate(runs)]
        choice, ok = QInputDialog.getItem(
            self, "Обсудить сводку", "Сохранённые версии", labels, 0, False
        )
        if ok:
            self.dialog = asyncio.run(discuss(self.runtime, runs[labels.index(choice)]))
            self.render()

    def settings(self, section=AI):
        from src.desktop.preferences import Preferences

        Preferences(self.profile, section, self).exec()
        self.runtime = create_runtime()
        self.render()

    def summaries(self):
        from PySide6.QtWidgets import QGridLayout

        from src.chat.summaries import summary_cards
        from src.integrations.onec.odata import ODataSettings

        self.reset("Сводки", False)
        self.feed.addWidget(
            text(
                "Последние закрытые периоды. Для других дат задайте вопрос в чате.",
                "hint",
            )
        )
        grid = QGridLayout()
        grid.setSpacing(12)
        cfg = ODataSettings()
        for i, card in enumerate(
            summary_cards(available=cfg.report_through if cfg.enabled else None)
        ):
            widget, b = panel()
            b.addWidget(text(card.title, "title"))
            b.addWidget(text(card.dates))
            b.addSpacing(12)
            b.addWidget(
                button(
                    "Получить сводку",
                    lambda c=card: self.ask(c.title + " · " + c.dates, c),
                    "primary",
                )
            )
            grid.addWidget(widget, i // 2, i % 2)
        self.feed.addLayout(grid)
        self.feed.addStretch()
        self.feed.addWidget(button("Вернуться в чат", self.render))

    def match(self, m):
        from src.chat.actions import candidates, link

        try:
            _, row, items = asyncio.run(candidates(self.runtime.settings, m))
            if not items:
                self.status.setText("В каталоге этой версии нет номенклатуры 1С.")
                return
            names = [f"{i + 1}. {v.article} · {v.label}" for i, v in enumerate(items)]
            name, ok = QInputDialog.getItem(
                self, "Соответствие с 1С", row.label, names, 0, False
            )
            if not ok:
                return
            variant, ok = QInputDialog.getText(
                self,
                "Характеристика",
                "Идентификатор характеристики 1С, если она используется",
            )
            if (
                ok
                and QMessageBox.question(
                    self,
                    "Проверка соответствия",
                    f"{row.article} · {row.label} → {name}. Подтвердить соответствие один к одному в штуках?",
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No,
                )
                == QMessageBox.Yes
            ):
                asyncio.run(
                    link(self.runtime.settings, m, names.index(name), variant.strip())
                )
                self.status.setText("Соответствие сохранено локально.")
        except Exception:
            self.status.setText("Проверьте товар и характеристику 1С.")

    def ask(self, value, card=None):
        if self.task:
            return
        if card:
            self.new()
        self.reset(self.dialog.title if self.dialog.messages else "Чат")
        for raw in self.dialog.messages:
            bubble(self, raw)
        bubble(self, {"role": "user", "content": value})
        self.partial = text("", "copy")
        self.feed.addWidget(self.partial)
        self.feed.addStretch()
        QTimer.singleShot(0, self.bottom)
        chat = Chat(self.runtime, self.dialog)
        self.launch(
            lambda task: chat.ask(
                value, task.progress.emit, task.chunk.emit, card=card
            ),
            chat=True,
        )

    def append_chunk(self, delta):
        self.partial.setText(self.partial.text() + delta)
        self.bottom()

    def cancel(self):
        if self.task and self.task.cancellable:
            self.stop.setEnabled(False)
            self.activity.stopping()
            self.task.cancel()

    def launch(
        self,
        operation,
        *,
        cancellable=True,
        chat=False,
        error="Не удалось выполнить операцию. Проверьте подключения и файл.",
    ):
        if self.task:
            return
        self.task = Task(self, operation, cancellable)
        self.task.progress.connect(self.activity.show_stage)
        if chat:
            self.task.chunk.connect(self.append_chunk)
        self.task.finished.connect(self.finished)
        self.error = error
        self.stop.setEnabled(True)
        self.stop.setVisible(cancellable)
        self.send.hide()
        self.status.hide()
        self.activity.begin(
            "Начинаю обработку запроса…" if chat else "Подготавливаю документ…"
        )
        self.controls(False)
        self.task.start()

    def controls(self, enabled):
        for widget in (self.rail, self.head, self.input):
            widget.setEnabled(enabled)
        from PySide6.QtWidgets import QPushButton

        for button_ in self.scroll.findChildren(QPushButton):
            button_.setEnabled(enabled)

    def finished(self):
        task, self.task = self.task, None
        if recover_interrupted(self.dialog):
            asyncio.run(self.runtime.memory.save_conversation(self.dialog))
        self.activity.end()
        self.status.show()
        self.controls(True)
        self.stop.hide()
        self.send.show()
        self.render()
        if task.failed:
            self.status.setText(self.error)
        elif isinstance(task.value, str):
            self.status.setText(task.value)
        task.deleteLater()
        if self.closing:
            self.close()

    def closeEvent(self, event):
        if self.task:
            self.closing = True
            self.cancel()
            self.activity.stage.setText("Завершаю текущую операцию…")
            event.ignore()
            return
        try:
            atomic_write(self.geometry_path, bytes(self.saveGeometry()))
        except OSError:
            pass
        event.accept()


def main():
    os.environ["LLM_PROVIDER"] = "yandex"
    profile = Profile()
    profile.activate()
    app = QApplication(sys.argv[:1])
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    window = Window(profile)
    window.show()
    return app.exec()
