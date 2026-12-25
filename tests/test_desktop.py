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


def test_interactive_charts(qt):
    from PySide6.QtCore import QPoint, QPointF, Qt, QTimer
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from src.chat.messages import Chart
    from src.desktop.plots import Charts

    bars = Chart(
        title="По каналам",
        unit="₽",
        series={
            "Ранее": {"А": "0", "Б": None, "В": "-5"},
            "Сейчас": {"А": "12000.0102", "Б": "12", "В": "0"},
        },
    )
    line = Chart(
        title="Динамика",
        unit="шт.",
        kind="line",
        series={"Продажи": {"Пн": "10", "Вт": None, "Ср": "12"}},
    )
    graph = Charts([bars, line])
    graph.resize(560, 400)
    graph.show()
    QTest.qWait(20)
    canvas = graph.canvas
    pos = canvas.getViewBox().mapViewToScene(QPointF(0, 0)).toPoint()
    pos.setY(canvas.height() // 2)
    QTest.mouseClick(canvas.viewport(), Qt.LeftButton, pos=pos)
    assert canvas.pinned and canvas.tip.isVisible()
    assert "0 ₽" in canvas.tip.text() and "12\u202f000,0102 ₽" in canvas.tip.text()
    canvas.hover(canvas.getViewBox().mapViewToScene(QPointF(1, 2)))
    assert canvas.marker.value() == 0
    QTest.mouseClick(canvas.viewport(), Qt.LeftButton, pos=pos)
    assert not canvas.pinned
    canvas.inspect(1)
    assert "нет данных" in canvas.tip.text()

    graph.switches["Ранее"].click()
    canvas.inspect(1)
    assert "Ранее" not in canvas.tip.text()
    graph.switches["Сейчас"].click()
    assert graph.switches["Сейчас"].isChecked()

    def wheel(modifier):
        event = QWheelEvent(
            pos,
            canvas.viewport().mapToGlobal(pos),
            QPoint(),
            QPoint(0, 120),
            Qt.NoButton,
            modifier,
            Qt.ScrollUpdate,
            False,
        )
        QApplication.sendEvent(canvas.viewport(), event)
        return event

    before = canvas.viewRange()
    assert not wheel(Qt.NoModifier).isAccepted()
    assert canvas.viewRange() == before
    wheel(Qt.ControlModifier)
    assert canvas.viewRange() != before and graph.reset.isVisible()
    graph.reset.click()
    assert graph.reset.isHidden()
    graph.selector.setCurrentIndex(1)
    assert list(canvas.items_by_name) == ["Продажи"] and not canvas.pinned
    canvas.inspect(1)
    assert "нет данных" in canvas.tip.text()
    opened = []

    def close_graph():
        dialog = qt.activeModalWidget()
        opened.append(dialog.findChild(Charts).selector.currentIndex())
        dialog.reject()

    QTimer.singleShot(20, close_graph)
    graph.expand()
    assert opened == [1]
    graph.close()


def test_restore_chart_bubble_and_toggle_details(qt, tmp_path):
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QPushButton

    from src.chat.messages import Chart, Highlight, Message
    from src.desktop.plots import Charts
    from src.desktop.window import Window
    from src.preferences.profile import Profile

    win = Window(Profile(tmp_path))
    win.resize(780, 530)
    win.show()
    answer = Message(
        role="assistant",
        content="Сводка. Данные частичные.\n\n- Детали",
        highlights=[Highlight(label="Выручка", value="120000", unit="₽")],
        plots=[Chart(title="Продажи", unit="шт.", series={"Сейчас": {"Товар": "12"}})],
    )
    win.dialog.messages = [{"role": "user", "content": "Покажи отчёт"}, answer.saved()]
    win.render()
    QTest.qWait(50)
    assert win.scroll.findChild(Charts).isVisible()
    assert not win.scroll.horizontalScrollBar().maximum()
    toggle = next(
        b
        for b in win.scroll.findChildren(QPushButton)
        if b.text() == "Показать подробности"
    )
    toggle.click()
    assert toggle.text() == "Свернуть подробности"
    win.render()
    QTest.qWait(10)
    win.close()


def test_interrupted_question_is_only_prefilled(qt):
    from types import SimpleNamespace

    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QPushButton, QVBoxLayout, QWidget

    from src.chat.messages import Message, new_dialog
    from src.chat.turn import recover_interrupted
    from src.desktop.messages import Editor, bubble

    dialog = new_dialog()
    dialog.messages = [
        Message(role="user", content="Выручка за ноябрь").saved(),
        Message(role="assistant", pending=True).saved(),
    ]
    assert recover_interrupted(dialog)
    parent = QWidget()
    win = SimpleNamespace(input=Editor(parent), feed=QVBoxLayout(parent), dialog=dialog)
    bubble(win, dialog.messages[-1])
    buttons = win.feed.itemAt(0).widget().findChildren(QPushButton)
    assert len(buttons) == 1
    buttons[0].click()
    assert win.input.toPlainText() == "Выручка за ноябрь"
    win.input.setPlainText("Черновик")
    buttons[0].click()
    assert win.input.toPlainText() == "Черновик" and len(dialog.messages) == 2
    parent.deleteLater()
    qt.sendPostedEvents(None, QEvent.DeferredDelete)
