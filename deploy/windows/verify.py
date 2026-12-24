"""Локальная проверка состава пакета без сетевых операций и писем."""

import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


def verify():
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from src.chat.messages import Chart
    from src.desktop.plots import plot
    from src.desktop.preferences import Preferences
    from src.desktop.window import STYLE, Window
    from src.preferences.profile import Profile
    from src.reports.owners.pdf_exports import weasyprint_executable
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
        graph = plot(Chart(title="Ряд", unit="шт.", series={"Факт": {"A": "2"}}))
        app.processEvents()
        renderer = weasyprint_executable()
        checks = {
            "tools": any(
                tool.name == "create_owner_report"
                for tool in working_chat_tools(win.runtime).agent_tools(
                    reuse_results=True
                )
            ),
            "window": not win.grab().isNull(),
            "settings": not dialog.grab().isNull(),
            "plot": not graph.grab().isNull(),
            "renderer": bool(renderer and renderer.is_file()),
            "native": not any(
                name in sys.modules
                for name in ("streamlit", "plotly", "fastapi", "uvicorn")
            ),
        }
        graph.close()
        dialog.close()
        win.close()
    print(json.dumps(checks))
    return int(not all(checks.values()))
