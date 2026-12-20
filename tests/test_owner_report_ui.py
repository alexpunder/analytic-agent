"""Экран семи сохранённых разделов, навигация и каталог типовых задач."""

import asyncio
import json
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from src.agent.runtime import create_runtime
from src.reports.owners.constants import SECTION_TITLES
from src.reports.owners.models import OwnerReportRequest
from src.ui.owner_reports import PAGE, QUERY_KEY

APP = Path(__file__).resolve().parents[1] / "src/main.py"


@pytest.fixture
def owner_environment(monkeypatch):
    monkeypatch.setenv("AGENT_OWNER_REPORTS_ENABLED", "true")
    monkeypatch.setenv("WB_ENABLED", "true")
    monkeypatch.setenv("ONEC_ENABLED", "true")


def test_snapshot_direct_link_and_read_with_sources_disabled(
    owner_environment, monkeypatch
):
    service = create_runtime().owner_reports
    run = asyncio.run(service.create(OwnerReportRequest(week_start="2026-11-30")))
    assert run.status == "ready"

    def forbidden(*args, **kwargs):
        pytest.fail("Открытие снимка запускает источник, модель или сборку")

    monkeypatch.setattr("src.llm.OpenAIChatModel", forbidden)
    monkeypatch.setattr("src.reports.owners.service.load_demo_inputs", forbidden)
    monkeypatch.setattr("src.reports.owners.service.build_owner_report", forbidden)
    monkeypatch.setenv("WB_ENABLED", "false")
    monkeypatch.setenv("ONEC_ENABLED", "false")
    app = AppTest.from_file(APP, default_timeout=20)
    app.query_params[QUERY_KEY] = run.id
    app.run()
    assert not app.exception
    assert app.sidebar.radio[0].value == PAGE
    assert [tab.label for tab in app.tabs] == list(SECTION_TITLES.values())
    assert app.metric and app.dataframe and app.get("plotly_chart")
    overview = app.tabs[0]
    cards = {card.label: card.value for card in overview.metric}
    assert cards["Выручка выбранных каналов"] == "10\u202f700,10 ₽"
    assert cards["Изменение к прошлой неделе"] == "-700 (-6,14 %)"
    assert cards["Изменение к прошлому году"] == "2\u202f800 (35,44 %)"
    assert cards["Розница"] == "1\u202f600,10 ₽"
    assert cards["Ламода"] == "—"
    chart = json.loads(overview.get("plotly_chart")[0].proto.spec)["data"][0]
    assert chart["orientation"] == "h"
    assert "Розница" in chart["y"] and "Ламода" not in chart["y"]
    assert any("Демонстрационные показатели" in note.value for note in app.warning)
    assert next(b for b in app.button if b.label == "Обновить отчёт").disabled
    app.run()
    assert not app.exception and len(app.tabs) == 7


def test_catalogue_is_based_on_registered_entrypoints(owner_environment, monkeypatch):
    app = AppTest.from_file(APP).run()
    task = next(item for item in app.selectbox if item.label == "Задача")
    assert set(task.options) == {
        "Еженедельный отчёт руководителю",
        "Сводка Wildberries за неделю",
        "Сравнение магазинов",
    }
    monkeypatch.setenv("WB_ENABLED", "false")
    app.run()
    task = next(item for item in app.selectbox if item.label == "Задача")
    assert task.options == ["Сравнение магазинов"]
