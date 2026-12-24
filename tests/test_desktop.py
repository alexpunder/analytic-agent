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


def test_editor_and_bubbles(qt, tmp_path):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QPushButton

    from src.desktop.window import Window
    from src.preferences.profile import Profile

    win = Window(Profile(tmp_path))
    win.show()
    received = []
    win.ask = received.append
    win.input.setPlainText("Сводка")
    QTest.keyClick(win.input, Qt.Key_Return, Qt.ShiftModifier)
    assert not received
    QTest.keyClick(win.input, Qt.Key_Return)
    assert received == ["Сводка"]
    win.dialog.messages = [
        {
            "role": "assistant",
            "content": "**Ответ**\n\n" * 100,
            "attachment": True,
            "document_name": "Документ.pdf",
        }
    ]
    win.render()
    qt.processEvents()
    assert any(b.text() == "Открыть" for b in win.findChildren(QPushButton))
    QTest.qWait(60)
    assert win.scroll.verticalScrollBar().maximum() > 0
    win.close()


def test_stop_and_close(qt, tmp_path, monkeypatch):
    import asyncio

    from PySide6.QtTest import QTest

    from src.desktop.window import Window
    from src.preferences.profile import Profile

    async def stream(*a, **kw):
        yield "Начало"
        await asyncio.sleep(10)

    monkeypatch.setattr("src.chat.turn.stream_reply", stream)
    win = Window(Profile(tmp_path))
    win.show()
    win.ask("Тест отмены")
    for _ in range(100):
        QTest.qWait(20)
        if win.partial.text():
            break
    assert win.partial.text() == "Начало" and not win.send.isVisible()
    assert win.activity.isVisible() and win.activity.timer.isActive()
    assert "Анализирую запрос" in win.activity.stage.text()
    win.activity.toggle.click()
    assert win.activity.history.isVisible()
    win.activity.started -= 65
    win.activity.tick()
    assert win.activity.elapsed.text().startswith("01:")
    win.cancel()
    assert "Останавливаю" in win.activity.stage.text()
    win.close()
    for _ in range(100):
        QTest.qWait(20)
        if not win.task:
            break
    assert not win.task and not win.isVisible()
    assert not win.activity.timer.isActive()
    assert "отменено" in win.dialog.messages[-1]["content"]


def test_settings_and_summaries(qt, tmp_path, monkeypatch):
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QLineEdit, QPushButton

    from scripts.desktop_cases import synthetic
    from src.desktop.preferences import Preferences
    from src.desktop.window import Window
    from src.preferences.checks import RASK
    from src.preferences.profile import Profile
    from src.preferences.setup import SECTIONS

    monkeypatch.setattr("src.preferences.profile.protect", lambda data, **kw: data)
    with synthetic() as state:
        win = Window(Profile(tmp_path))
        win.show()
        d = Preferences(win.profile, parent=win)
        d.show()
        for section in SECTIONS:
            d.groups.setCurrentText(section)
            qt.processEvents()
        d.groups.setCurrentText(RASK)
        d.fields["RASK_API_KEY"].setText("synthetic")
        d.save()
        for _ in range(120):
            QTest.qWait(20)
            if not d.task:
                break
        assert d.fields["RASK_API_KEY"].echoMode() == QLineEdit.Password
        assert not d.fields["RASK_API_KEY"].text()
        assert win.profile.values()["RASK_API_KEY"] == "synthetic"
        d.close()
        win.summaries()
        buttons = [
            b
            for b in win.scroll.findChildren(QPushButton)
            if b.text() == "Получить сводку"
        ]
        assert len(buttons) == 4
        buttons[0].click()
        import time

        for _ in range(300):
            qt.processEvents()
            time.sleep(0.02)
            if not win.task:
                break
        assert win.dialog.messages[-1].get("document_name", "").endswith(".pdf")
        win.new()
        win.select(win.history.item(0))
        assert win.dialog.messages[-1]["attachment"] and state.collections == 1
        win.close()
