"""Локальная проверка состава пакета без сетевых операций и писем."""

import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


def _worker_ready(pipe):
    """Проверить загрузку расчётных модулей в дочернем процессе установленного приложения."""
    from src.analytics.decision_worker import Computation
    from src.chat.strategy import operation

    with pipe:
        pipe.send((Computation().search is None, operation("Сравни стратегии")))


def check_worker():
    """Запустить отдельный экземпляр через тот же механизм Windows, что и при поиске."""
    from multiprocessing import get_context

    ctx = get_context("spawn")
    reader, sender = ctx.Pipe(duplex=False)
    process = ctx.Process(target=_worker_ready, args=(sender,), daemon=True)
    process.start()
    sender.close()
    try:
        if not reader.poll(30) or reader.recv() != (True, "search_strategies"):
            return False
        process.join(timeout=10)
        return process.exitcode == 0
    finally:
        reader.close()
        if process.is_alive():
            process.terminate()
            process.join()
        process.close()


def verify():
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from src.chat.messages import Chart
    from src.desktop.plots import Charts
    from src.desktop.preferences import Preferences
    from src.desktop.window import STYLE, Window
    from src.preferences.profile import Profile
    from src.reports.owners.pdf_exports import weasyprint_executable
    from src.reports.owners.weasy_pdf import render_html_pdf
    from src.tools.working_owners import working_chat_tools

    app = QApplication([])
    app.setStyleSheet(STYLE)
    with (
        TemporaryDirectory() as folder,
        patch.dict(
            os.environ, {"AGENT_MEMORY_DB_PATH": str(Path(folder) / "memory.sqlite3")}
        ),
    ):
        profile = Profile(folder)
        win = Window(profile)
        win.setAttribute(Qt.WA_DontShowOnScreen)
        win.show()
        win.summaries()
        dialog = Preferences(profile, parent=win)
        dialog.setAttribute(Qt.WA_DontShowOnScreen)
        dialog.show()
        graph = Charts(
            [
                Chart(title="Выручка", unit="₽", series={"Канал": {"A": "2"}}),
                Chart(
                    title="По неделям",
                    unit="шт.",
                    forecast_label="Прогноз",
                    series={
                        "Факт": {"A": "0", "B": None},
                        "Прогноз": {"A": None, "B": "12.5"},
                    },
                ),
            ]
        )
        graph.setAttribute(Qt.WA_DontShowOnScreen)
        graph.resize(560, 400)
        graph.show()
        win.activity.begin("Начало проверки")
        win.activity.show_stage("Проверяю графики")
        win.activity.expand()
        app.processEvents()
        graph.selector.setCurrentIndex(1)
        graph.switches["Факт"].click()
        app.processEvents()
        graph.canvas.inspect(1)
        renderer = weasyprint_executable()
        checks = {
            "decision_worker": check_worker(),
            "tools": any(
                tool.name == "create_owner_report"
                for tool in working_chat_tools(win.runtime).agent_tools(
                    reuse_results=True
                )
            ),
            "window": not win.grab().isNull(),
            "settings": not dialog.grab().isNull(),
            "plot": not graph.grab().isNull(),
            "interactive": "12,5 шт." in graph.canvas.tip.text()
            and "Факт" not in graph.canvas.tip.text(),
            "progress": win.activity.timer.isActive()
            and "Начало проверки" in win.activity.history.text(),
            "renderer": bool(renderer and renderer.is_file()),
            "pdf": render_html_pdf(
                '<meta charset="utf-8"><h1>Проверка отчёта</h1>', renderer
            ).startswith(b"%PDF-"),
            "native": not any(
                name in sys.modules
                for name in ("streamlit", "plotly", "fastapi", "uvicorn")
            ),
        }
        win.activity.end()
        graph.close()
        dialog.close()
        win.close()
    print(json.dumps(checks))
    return int(not all(checks.values()))
