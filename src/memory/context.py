"""Ограничение контекста целыми ходами, без разрыва tool call/result."""

from pydantic_ai.messages import ModelMessage, ModelRequest, UserPromptPart


def recent_turns(history: list[ModelMessage], max_turns: int) -> list[ModelMessage]:
    if max_turns < 1:
        raise ValueError("max_turns должен быть положительным")
    starts = [
        index
        for index, message in enumerate(history)
        if isinstance(message, ModelRequest)
        and any(isinstance(part, UserPromptPart) for part in message.parts)
    ]
    if len(starts) <= max_turns:
        return list(history)
    return history[starts[-max_turns] :]
