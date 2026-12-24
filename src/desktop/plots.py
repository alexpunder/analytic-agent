"""Проекция типизированных рядов без заполнения пропусков."""

import pyqtgraph as pg
from PySide6.QtCore import Qt


def plot(chart):
    widget = pg.PlotWidget(background="white")
    widget.setMinimumHeight(245)
    widget.setMaximumHeight(300)
    widget.setMenuEnabled(False)
    widget.hideButtons()
    widget.setMouseEnabled(x=False, y=False)
    widget.setLabel("left", chart.unit)
    widget.showGrid(y=True, alpha=0.15)
    widget.addLegend(offset=(8, 4), labelTextColor="#233352")
    keys = list(dict.fromkeys(k for row in chart.series.values() for k in row))
    x = list(range(len(keys)))
    axis = widget.getAxis("bottom")
    axis.setTicks(
        [
            [
                (i, k[5:] if chart.forecast_label else k)
                for i, k in enumerate(keys)
                if i % max(1, len(x) // 6) == 0
            ]
        ]
    )
    for i, (name, series) in enumerate(chart.series.items()):
        y = [
            float(series[k]) if series.get(k) is not None else float("nan")
            for k in keys
        ]
        color = ("#146E69", "#C86430", "#4863B3")[i % 3]
        if chart.forecast_label:
            style = Qt.DashLine if name == chart.forecast_label else Qt.SolidLine
            widget.plot(
                x,
                y,
                connect="finite",
                name=name,
                pen=pg.mkPen(color, width=2, style=style),
                symbol="o",
                symbolSize=5,
                symbolBrush=color,
                symbolPen=color,
            )
        else:
            width = 0.8 / len(chart.series)
            points = [
                (j - 0.4 + width * (i + 0.5), v)
                for j, v in enumerate(y)
                if series.get(keys[j]) is not None
            ]
            if points:
                widget.addItem(
                    pg.BarGraphItem(
                        x=[p[0] for p in points],
                        height=[p[1] for p in points],
                        width=width * 0.95,
                        brush=color,
                        pen=None,
                        name=name,
                    )
                )
    return widget
