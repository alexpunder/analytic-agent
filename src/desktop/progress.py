"""Видимый ход одной задачи. Время и этапы отражают реальные события."""

from time import monotonic

from PySide6.QtCore import QTimer, Slot
from PySide6.QtWidgets import QFrame, QHBoxLayout, QProgressBar, QVBoxLayout

from src.desktop.widgets import button, text


class Activity(QFrame):
    """Панель над вводом остаётся видимой при прокрутке длинной беседы."""

    def __init__(self):
        super().__init__()
        self.setObjectName("activity")
        self.setStyleSheet("""
            QFrame#activity {background:#e5f4f1;border:1px solid #b7ddd5;border-radius:12px;}
            QLabel#stage {color:#105c57;font-weight:600;}
            QLabel#elapsed {color:#105c57;font-weight:600;}
            QProgressBar {background:#c9e6e1; border:none; border-radius:2px;}
            QProgressBar::chunk {background:#138477;border-radius:2px;}
            QPushButton {background:transparent;color:#105c57;border:none;padding:4px;}
        """)
        box = QVBoxLayout(self)
        box.setContentsMargins(15, 9, 15, 12)
        top = QHBoxLayout()
        self.stage = text("", "stage")
        self.elapsed = text("", "elapsed")
        self.elapsed.setWordWrap(False)
        self.toggle = button("Этапы ▾", self.expand)
        top.addWidget(self.stage, 1)
        top.addWidget(self.elapsed)
        top.addWidget(self.toggle)
        box.addLayout(top)
        self.history = text("", "hint")
        box.addWidget(self.history)
        bar = QProgressBar()
        bar.setRange(0, 0)
        bar.setTextVisible(False)
        bar.setFixedHeight(4)
        bar.setAccessibleName("Выполняется запрос")
        box.addWidget(bar)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.hide()

    def begin(self, label):
        self.started = monotonic()
        self.cancelling = False
        self.events = []
        self.history.hide()
        self.toggle.setText("Этапы ▾")
        self.tick()
        self.show_stage(label)
        self.timer.start(250)
        self.show()

    def tick(self):
        minutes, seconds = divmod(int(monotonic() - self.started), 60)
        self.elapsed.setText(f"{minutes:02}:{seconds:02}")

    @Slot(str)
    def show_stage(self, label):
        if self.cancelling or not label or (self.events and self.events[-1] == label):
            return
        self.events.append(label)
        self.stage.setText(label)
        self.toggle.setVisible(len(self.events) > 1)
        self.history.setText(
            "\n".join(
                f"{i}.  {event}"
                for i, event in list(enumerate(self.events[:-1], 1))[-4:]
            )
        )

    def expand(self):
        opened = self.history.isHidden()
        self.history.setVisible(opened)
        self.toggle.setText("Скрыть ▴" if opened else "Этапы ▾")

    def stopping(self):
        self.show_stage("Останавливаю задачу…")
        self.cancelling = True

    def end(self):
        self.timer.stop()
        self.hide()
