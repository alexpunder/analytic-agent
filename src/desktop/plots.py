"""Интерактивная диаграмма из сохранённых данных чата, без web-движка."""

import math
from datetime import date
from decimal import Decimal, InvalidOperation

import pyqtgraph as pg
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from src.chat.messages import Chart
from src.desktop.widgets import button, text
from src.reports.formatting import exact_label

COLORS = ("#12796e", "#d27a2d", "#506aca", "#9659a4", "#c34961", "#387fac", "#90812a")


def number(value):
    if value is not None:
        try:
            d = Decimal(value)
            if d.is_finite() and math.isfinite(float(d)):
                return d
        except (InvalidOperation, ValueError, OverflowError):
            pass
    return None


def label(key, *, short=False):
    try:
        day = date.fromisoformat(key)
    except ValueError:
        return key if not short or len(key) <= 12 else key[:10] + "…"
    return day.strftime("%d.%m" if short else "%d.%m.%Y")


def series_color(name, index):
    if name in {"База сравнения", "Предыдущий период"}:
        return "#88a3bf"
    if name == "Выбранный период":
        return COLORS[0]
    return COLORS[index % len(COLORS)]


class AmountAxis(pg.AxisItem):
    def tickStrings(self, values, scale, spacing):
        decimals = (
            min(8, max(0, -Decimal(str(spacing)).normalize().as_tuple().exponent))
            if spacing
            else 0
        )
        return [exact_label(round(Decimal(str(value)), decimals)) for value in values]


class Selector(QComboBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(pg.mkPen("#476480", width=1.6))
        x, y = self.width() - 16, self.height() // 2
        painter.drawLine(x - 4, y - 2, x, y + 2)
        painter.drawLine(x, y + 2, x + 4, y - 2)
        painter.end()

    def wheelEvent(self, event):
        event.ignore()


class Canvas(pg.PlotWidget):
    """Колесо прокручивает чат. Ctrl с колесом меняет масштаб графика."""

    zoomed = Signal(bool)

    def __init__(self):
        super().__init__(
            background="white", axisItems={"left": AmountAxis(orientation="left")}
        )
        self.setMinimumHeight(174)
        self.setMenuEnabled(False)
        self.hideButtons()
        self.setMouseEnabled(x=True, y=True)
        self.getViewBox().setMouseMode(pg.ViewBox.PanMode)
        self.showGrid(y=True, alpha=0.16)
        for side in ("left", "bottom"):
            axis = self.getAxis(side)
            axis.setPen("#d4dfe8")
            axis.setTextPen("#536982")
            axis.setStyle(tickLength=0, tickTextOffset=7)
            axis.enableAutoSIPrefix(False)
        self.getAxis("left").setStyle(autoExpandTextSpace=True)
        self.keys = []
        self.items_by_name = {}
        self.marker = pg.InfiniteLine(
            angle=90, pen=pg.mkPen("#70859e", style=Qt.DotLine)
        )
        self.marker.setZValue(5)
        self.tip = QLabel(self.viewport())
        self.tip.setTextFormat(Qt.PlainText)
        self.tip.setWordWrap(True)
        self.tip.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.tip.setStyleSheet(
            "background:#172f46;color:white;padding:8px;border-radius:7px;font-size:9pt;"
        )
        self.dismiss()
        self.scene().sigMouseMoved.connect(self.hover)
        self.scene().sigMouseClicked.connect(self.click)
        self.getViewBox().sigRangeChangedManually.connect(self.moved)
        self.getViewBox().sigXRangeChanged.connect(self.ticks)

    def draw(self, chart: Chart):
        self.dismiss()
        self.clear()
        self.items_by_name.clear()
        self.keys = list(dict.fromkeys(k for row in chart.series.values() for k in row))
        self.chart = chart
        self.addItem(self.marker, ignoreBounds=True)
        if not self.keys:
            return
        x = list(range(len(self.keys)))
        lines = chart.kind == "line" or bool(chart.forecast_label)
        for i, (name, series) in enumerate(chart.series.items()):
            color = series_color(name, i)
            values = [number(series.get(k)) for k in self.keys]
            if lines:
                style = Qt.DashLine if name == chart.forecast_label else Qt.SolidLine
                item = self.plot(
                    x,
                    [float(v) if v is not None else math.nan for v in values],
                    connect="finite",
                    pen=pg.mkPen(color, width=2.4, style=style),
                    symbol="o",
                    symbolSize=6,
                    symbolBrush=color,
                    symbolPen="w",
                    antialias=True,
                )
            else:
                width = 0.68 / len(chart.series)
                points = [
                    (j - 0.34 + width * (i + 0.5), float(v))
                    for j, v in enumerate(values)
                    if v is not None
                ]
                item = pg.BarGraphItem(
                    x=[p[0] for p in points],
                    height=[p[1] for p in points],
                    width=width * 0.92,
                    pen=None,
                    brush=color,
                )
                self.addItem(item)
            self.items_by_name[name] = item
        self.fit()

    def ticks(self, *_):
        if not self.keys:
            return
        left, right = self.viewRange()[0]
        visible = [i for i in range(len(self.keys)) if left <= i <= right]
        width = max(1, self.getViewBox().width())
        labels = [(i, label(self.keys[i], short=True)) for i in visible]
        metrics = self.fontMetrics()
        if self.chart.kind == "line" or self.chart.forecast_label:
            longest = max((metrics.horizontalAdvance(t) for i, t in labels), default=1)
            stride = max(1, math.ceil(len(labels) * (longest + 12) / width))
            labels = labels[::stride]
        else:
            # Столбцы сохраняют подписи всех категорий даже в узком окне.
            space = max(24, int(width / max(1, right - left)) - 6)
            labels = [
                (i, metrics.elidedText(t, Qt.ElideRight, space)) for i, t in labels
            ]
        self.getAxis("bottom").setTicks([labels])

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if "keys" in self.__dict__:
            self.ticks()
            self.dismiss()

    def fit(self):
        self.dismiss()
        self.autoRange(padding=0.09)
        self.setXRange(-0.55, max(0.55, len(self.keys) - 0.45), padding=0)
        self.ticks()
        self.zoomed.emit(False)

    def moved(self, *_):
        self.dismiss()
        self.zoomed.emit(True)

    def show_series(self, name, enabled):
        self.items_by_name[name].setVisible(enabled)
        self.fit()

    def wheelEvent(self, event):
        if not event.modifiers() & Qt.ControlModifier:
            event.ignore()
            return
        self.moved()
        super().wheelEvent(event)

    def dismiss(self):
        self.pinned = False
        self.marker.hide()
        self.tip.hide()

    def leaveEvent(self, event):
        if not self.pinned:
            self.dismiss()
        super().leaveEvent(event)

    def index_at(self, pos):
        view = self.getViewBox()
        if self.keys and view.sceneBoundingRect().contains(pos):
            index = round(view.mapSceneToView(pos).x())
            if 0 <= index < len(self.keys):
                return index

    def hover(self, pos):
        if self.pinned:
            return
        index = self.index_at(pos)
        if index is None:
            self.dismiss()
        else:
            self.inspect(index)

    def click(self, event):
        if event.button() == Qt.LeftButton:
            index = self.index_at(event.scenePos())
            unlock = index is None or (self.pinned and self.marker.value() == index)
            self.dismiss()
            if not unlock:
                self.inspect(index)
                self.pinned = True

    def inspect(self, index):
        key = self.keys[index]
        rows = [label(key)]
        for name, item in self.items_by_name.items():
            if item.isVisible():
                v = number(self.chart.series[name].get(key))
                value = (
                    "нет данных" if v is None else f"{exact_label(v)} {self.chart.unit}"
                )
                rows.append(f"{name}   {value}")
        self.marker.setPos(index)
        self.marker.show()
        self.tip.setText("\n".join(rows))
        max_width = max(150, int(self.width() * 0.56))
        self.tip.setMaximumWidth(max_width)
        self.tip.adjustSize()
        self.tip.resize(
            self.tip.width(),
            max(self.tip.height(), self.tip.heightForWidth(self.tip.width())),
        )
        x = int(self.getViewBox().mapViewToScene(pg.Point(index, 0)).x())
        self.tip.move(
            max(2, x - self.tip.width() - 12)
            if x > self.width() / 2
            else min(x + 12, self.width() - self.tip.width() - 2),
            6,
        )
        self.tip.show()
        self.tip.raise_()


class Charts(QWidget):
    def __init__(self, charts, *, large=False, initial=0):
        super().__init__()
        self.charts = charts
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        top = QHBoxLayout()
        layout.addLayout(top)
        self.selector = Selector()
        self.selector.setStyleSheet(
            "QComboBox {font-weight:600;} QComboBox::drop-down {width:26px;border:0;}"
        )
        self.selector.setAccessibleName("Выберите график")
        self.selector.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.selector.addItems([f"{chart.title} · {chart.unit}" for chart in charts])
        self.selector.setCurrentIndex(initial)
        if len(charts) > 1:
            top.addWidget(self.selector, 1)
        else:
            top.addWidget(text(self.selector.currentText(), "graphTitle"), 1)
            self.selector.setParent(self)
            self.selector.hide()
        self.canvas = Canvas()
        self.reset = button("Сбросить", self.canvas.fit)
        self.reset.setToolTip("Вернуть исходный масштаб")
        self.canvas.zoomed.connect(self.reset.setVisible)
        self.reset.hide()
        top.addWidget(self.reset)
        if not large:
            self.canvas.setFixedHeight(204)
            top.addWidget(button("Развернуть", self.expand))
        self.legend = QGridLayout()
        self.legend.setHorizontalSpacing(5)
        self.legend.setVerticalSpacing(3)
        layout.addLayout(self.legend)
        layout.addWidget(self.canvas, 1)
        self.caption = text("", "hint")
        layout.addWidget(self.caption)
        self.selector.currentIndexChanged.connect(self.select)
        self.select(initial)

    def select(self, index):
        chart = self.charts[index]
        self.canvas.draw(chart)
        while self.legend.count():
            widget = self.legend.takeAt(0).widget()
            widget.hide()
            widget.deleteLater()
        self.switches = {}
        for i, name in enumerate(chart.series):
            color = series_color(name, i)
            chip = QPushButton(name)
            chip.setToolTip(name + " · скрыть или показать ряд")
            chip.setCursor(Qt.PointingHandCursor)
            chip.setCheckable(True)
            chip.setChecked(True)
            chip.setStyleSheet(
                "QPushButton {font-size:9pt;color:#61758a;background:#f4f6f9;padding:4px 6px;border-radius:4px;border:0;border-left:4px solid #d5dfe7;}"
                "QPushButton:checked {color:#21354a;background:#edf3f7;border-left:4px solid "
                + color
                + ";}"
                "QPushButton:hover {background:#dce9ef;}"
            )
            if len(chart.series) == 1:
                chip.setEnabled(False)
                chip.setToolTip("")
                chip.setCursor(Qt.ArrowCursor)
            else:
                chip.toggled.connect(lambda checked, n=name: self.toggle(n, checked))
            columns = 2 if len(chart.series) == 4 else 3
            self.legend.addWidget(chip, i // columns, i % columns)
            self.switches[name] = chip
        self.canvas.ticks()
        hint = "Наведите на точку или столбец. Щелчок закрепит значения. Ctrl + колесо меняет масштаб."
        if any(
            value is None
            for series in chart.series.values()
            for value in series.values()
        ):
            hint = "Пропуски означают отсутствие данных. " + hint
        self.caption.setText(" ".join(filter(None, [chart.caption, hint])))
        self.canvas.setAccessibleName(self.selector.currentText())

    def toggle(self, name, checked):
        if not any(w.isChecked() for w in self.switches.values()):
            self.switches[name].setChecked(True)
            return
        self.canvas.show_series(name, checked)

    def expand(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Сводка · Графики")
        area = self.screen().availableGeometry()
        dialog.resize(min(1080, area.width()), min(660, area.height()))
        layout = QVBoxLayout(dialog)
        graph = Charts(self.charts, large=True, initial=self.selector.currentIndex())
        for name, chip in self.switches.items():
            graph.switches[name].setChecked(chip.isChecked())
        layout.addWidget(graph)
        layout.addWidget(button("Закрыть", dialog.accept), 0, Qt.AlignRight)
        dialog.exec()
        dialog.deleteLater()


def plot(chart):
    return Charts([chart])
