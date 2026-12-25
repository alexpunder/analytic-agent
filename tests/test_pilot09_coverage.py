import pytest

from scripts.pilot09.fixtures import profile, seed
from scripts.pilot09.meter import session
from scripts.pilot_cases import cases
from src.chat.actions import archive
from src.chat.messages import new_dialog
from src.chat.turn import Chat
from src.tools.products import archived_projection


@pytest.mark.anyio
async def test_sales_windows_from_chat(tmp_path, monkeypatch):
    from scripts.pilot09 import meter

    monkeypatch.setattr(meter, "BASE", tmp_path)
    with session("offline-windows"), profile(next(iter(cases()))) as (runtime, catalog):
        await seed(runtime, catalog)
        for horizon in (1, 4, 8, 13, 26):
            chat = Chat(runtime, new_dialog())
            prompt = f"Прогноз продаж A12 на WB на {horizon} недель за прошлую неделю"
            answer = await chat.ask(prompt)
            assert not answer.failed and answer.forecast_ref, answer.content
            f = await archived_projection(
                archive(runtime.settings), answer.owner_report_id, answer.forecast_ref
            )
            assert f.horizon == horizon
            assert len(f.predictions) == horizon
            assert sum(f.predictions.values()) == 6 * horizon
            assert max(f.history) < min(f.predictions)
            assert answer.plots and answer.evidence
        chat = Chat(runtime, new_dialog())
        answer = await chat.ask(
            "В июне 2026 планируем закупки на октябрь–январь. Оцени продажи A12 на WB."
        )
        f = await archived_projection(
            archive(runtime.settings), answer.owner_report_id, answer.forecast_ref
        )
        assert f.horizon == 18 and len(f.preparation) == 13
        assert sum(f.predictions.values()) == 108
        assert max(f.history).isoformat() == "2026-06-22"
        assert min(f.predictions).isoformat() == "2026-09-28"
        assert "31.01.2027" in answer.content and "WAPE" in answer.content
