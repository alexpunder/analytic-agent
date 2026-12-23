"""Ограничение контекста целыми ходами, без разрыва tool call/result."""

from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ToolReturnPart,
    UserPromptPart,
)


def recent_turns(
    history: list[ModelMessage],
    max_turns: int,
    *,
    exclude_tool_returns: frozenset[str] = frozenset(),
) -> list[ModelMessage]:
    if max_turns < 1:
        raise ValueError("max_turns должен быть положительным")
    starts = [
        index
        for index, message in enumerate(history)
        if isinstance(message, ModelRequest)
        and any(isinstance(part, UserPromptPart) for part in message.parts)
    ]
    beginning = starts[-max_turns] if len(starts) > max_turns else 0
    if not exclude_tool_returns:
        return history[beginning:]
    boundaries = [
        beginning,
        *(index for index in starts if index > beginning),
        len(history),
    ]
    result = []
    for left, right in zip(boundaries, boundaries[1:], strict=False):
        turn = history[left:right]
        if not any(
            isinstance(part, ToolReturnPart) and part.tool_name in exclude_tool_returns
            for item in turn
            for part in item.parts
        ):
            result.extend(turn)
    return result
