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


@pytest.mark.anyio
async def test_local_discussion(monkeypatch):
    from scripts.desktop_cases import synthetic
    from src.agent.runtime import create_runtime
    from src.chat.actions import archive, discuss
    from src.chat.summaries import run_card, summary_cards
    from src.reports.owners.focus import report_focus

    with synthetic() as state:
        runtime = create_runtime()
        answer = await run_card(runtime, summary_cards()[0], [])
        state.fail = True
        run = (await archive(runtime.settings).recent_ready())[0]
        dialog = await discuss(runtime, run)
        assert answer.owner_report_id == report_focus(dialog.history)[0]
        assert state.collections == 1


def test_window_sizes(qt, tmp_path):
    from src.desktop.window import Window
    from src.preferences.profile import Profile

    window = Window(Profile(tmp_path))
    for w, h in ((800, 560), (1200, 820)):
        window.resize(w, h)
        window.show()
        qt.processEvents()
        assert window.width() == w and window.scroll.width() > 450
    window.close()
    assert window.geometry_path.is_file()
