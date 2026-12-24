import os

import pytest


@pytest.fixture(scope="module")
def qt():
    from PySide6.QtWidgets import QApplication

    previous = os.environ.get("QT_QPA_PLATFORM")
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication.instance() or QApplication([])
    yield app
    if previous is None:
        os.environ.pop("QT_QPA_PLATFORM", None)
    else:
        os.environ["QT_QPA_PLATFORM"] = previous


def test_plot(qt):
    from src.chat.messages import Chart
    from src.desktop.plots import plot

    for forecast in (None, "Прогноз"):
        data = Chart(
            title="Ряд",
            unit="руб.",
            forecast_label=forecast,
            series={"Факт": {"A": "0", "B": None}, "Прогноз": {"A": None, "B": "12"}},
        )
        view = plot(data)
        view.show()
        qt.processEvents()
        assert not view.grab().isNull()
        view.close()
