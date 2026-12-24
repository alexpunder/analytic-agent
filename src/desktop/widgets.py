"""Виджеты, общие для чата и диалогов."""

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

STYLE = """
QWidget {font: 10pt "Segoe UI"; color:#21354a;}
QMainWindow,QDialog, QScrollArea, QWidget#paper {background:#f6f8fb;}
QFrame#rail {background:#e8eef5; border-right:1px solid #dfe6ef;}
QFrame#panel {background:white; border:1px solid #dfe6ef; border-radius:14px;}
QFrame#you {background:#dcf2ed;border-radius:14px;}
QLabel {background: transparent; border:0;}
QLabel#title {font-size:16pt;font-weight:600;}
QLabel#brand {font-size:17pt;font-weight:700;color:#136860;}
QLabel#hint {color:#576c82;font-size:9pt;}
QLabel#warn {color:#98582f;background:#fff2df;padding:8px;border-radius:6px;}
QLabel#copy {font-size:11pt;}
QLabel#graphTitle {font-size:11pt;font-weight:600;}
QFrame#metric {background:#f0f5f8;border-radius:9px;}
QLabel#amount, QLabel#gain, QLabel#loss {font-size:13pt;font-weight:600;}
QLabel#gain {color:#067366;}
QLabel#loss {color:#b24d34;}
QPushButton {background:#fff; border:1px solid #d7e0e9;padding:9px 13px;border-radius:8px;font-weight:500;}
QPushButton:hover {background:#edf6f6;border-color:#98bebc;}
QPushButton#primary {background:#116c64;color:white;border:1px solid #116c64;}
QPushButton#primary:hover {background:#0b5952;}
QPushButton#flat {border:0;background:transparent;text-align:left;}
QPushButton#flat:hover {background:#dae3ed;}
QPushButton:disabled,QPushButton#primary:disabled {background:#e1e6ee;color:#8a97aa;border:0;}
QListWidget {background:transparent;outline:0;border:0;}
QListWidget::item {border-radius:8px;padding:10px 6px;}
QListWidget::item:hover {background:#dce7f1;}
QListWidget::item:selected {background:#d1e3e7;color:#125651;}
QPlainTextEdit,QLineEdit,QComboBox,QTimeEdit {background:#fff;border:1px solid #d4dfeb;border-radius:9px;padding:8px;selection-background-color:#157d73;}
QPlainTextEdit:focus,QLineEdit:focus {border:1px solid #16766c;}
QScrollArea {border:0;}
QScrollBar:vertical {background:transparent;width:9px;}
QScrollBar::handle:vertical {background:#c9d4e0;border-radius:4px;min-height:26px;}
QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical {height:0px;}
QToolTip {background:white;color:#233851;}
"""


def icon():
    pix = QPixmap(64, 64)
    pix.fill(Qt.transparent)
    paint = QPainter(pix)
    paint.setRenderHint(QPainter.Antialiasing)
    paint.setPen(Qt.NoPen)
    paint.setBrush(QColor("#116c64"))
    paint.drawRoundedRect(1, 1, 62, 62, 15, 15)
    for i, h in enumerate((16, 26, 38)):
        paint.setBrush(QColor("#ffffff" if i < 2 else "#86e6cf"))
        paint.drawRoundedRect(14 + i * 14, 50 - h, 9, h, 3, 3)
    paint.end()
    return QIcon(pix)


class Wrapped(QLabel):
    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.wordWrap() and self.width() > 0:
            self.setMinimumHeight(max(0, self.heightForWidth(self.width())))


def text(value, name="", *, markdown=False):
    w = Wrapped()
    w.setTextFormat(Qt.MarkdownText if markdown else Qt.PlainText)
    w.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
    w.setWordWrap(True)
    w.setObjectName(name)
    w.setText(value)
    return w


def button(label, callback, style=""):
    w = QPushButton(label)
    w.setObjectName(style)
    w.setCursor(Qt.PointingHandCursor)
    w.clicked.connect(lambda: callback())
    w.setAutoDefault(False)
    return w


def panel(name="panel", horizontal=False, margin=18):
    w = QFrame()
    w.setObjectName(name)
    box = (QHBoxLayout if horizontal else QVBoxLayout)(w)
    box.setContentsMargins(margin, margin, margin, margin)
    box.setSpacing(10)
    return w, box
