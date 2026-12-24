from unittest.mock import patch

import pytest

from scripts.desktop_cases import synthetic
from src.agent.runtime import create_runtime
from src.chat.dialogue import restore
from src.chat.history import open_dialog
from src.chat.messages import new_dialog
from src.chat.turn import Chat


@pytest.fixture
def local():
    with synthetic(fixed=True), patch("src.llm.yandex_provider") as model:
        yield Chat(create_runtime(), new_dialog())
        model.assert_not_called()


@pytest.mark.anyio
async def test_scope_and_reopening(local):
    await local.ask("Сколько выручки у WB?")
    assert restore(local.dialog.messages).pending == "period"
    reply = await local.ask("За первую неделю июня")
    state = restore((await open_dialog(local.runtime.memory, local.dialog.id)).messages)
    assert state.report == reply.owner_report_id
    assert state.task.channels == ("wb",)
    assert state.period.label == "01.06.2026–07.06.2026"
    assert not restore(new_dialog().messages)
    assert not restore([{"role": "assistant", "dialogue": {"version": 99}}])
    assert not restore([{"role": "assistant", "content": "архив"}])
