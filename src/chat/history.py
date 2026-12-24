"""История бесед одного владельца без удаления связанных отчётов."""

from src.chat.turn import recover_interrupted


async def open_dialog(memory, dialog_id):
    dialog = await memory.load_conversation(dialog_id)
    if not dialog:
        raise ValueError("Диалог недоступен.")
    if recover_interrupted(dialog):
        await memory.save_conversation(dialog)
    return dialog


async def rename_dialog(memory, dialog, title):
    title = title.strip()
    if not title or len(title) > 200:
        raise ValueError("Введите название до 200 символов.")
    renamed = dialog.model_copy(update={"title": title})
    await memory.save_conversation(renamed)
    dialog.title = title


async def delete_dialog(memory, dialog_id, *, confirmed=False):
    if not confirmed:
        raise ValueError("Подтвердите удаление диалога.")
    await memory.delete_conversation(dialog_id)
