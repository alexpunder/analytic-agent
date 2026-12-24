import pytest

from src.agent.runtime import create_runtime
from src.chat.messages import Chart, Message, Table, new_dialog, visible_text


@pytest.mark.anyio
async def test_roundtrip_chat_without_model():
    runtime = create_runtime()
    dialog = new_dialog()
    dialog.messages = [
        {"role": "user", "content": "Архив"},
        Message(
            role="assistant",
            content="Итог",
            owner_report_id="sample",
            attachment=True,
            warnings=["Неполные данные"],
            tables=[Table(headers=["Товар"], rows=[["А"]])],
            plots=[
                Chart(
                    title="План",
                    unit="шт.",
                    series={"Спрос": {"пн": "12.10", "вт": None}},
                )
            ],
        ).saved(),
    ]
    await runtime.memory.save_conversation(dialog)
    restored = await runtime.memory.load_conversation(dialog.id)
    assert restored.messages == dialog.messages
    assert Message.model_validate(restored.messages[0]).tables == []
    assert (
        Message.model_validate(restored.messages[1]).plots[0].series["Спрос"]["пн"]
        == "12.10"
    )
    assert visible_text("Итог. ID: `internal`.") == "Итог."
