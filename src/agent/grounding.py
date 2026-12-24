"""Общие правила публикации подтверждённых ответов и сохранения пар инструментов."""

from collections import Counter
from dataclasses import dataclass, replace

from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)

OWNER_TOOLS = frozenset({"create_owner_report", "get_owner_report"})


@dataclass(frozen=True)
class GroundedAnswer:
    text: str
    status: str
    fact_count: int
    policy_version: str


def with_grounded_response(
    messages: list[ModelMessage], text: str, *, policy_metadata: dict
) -> list[ModelMessage]:
    """Сохранить показанный пользователю ответ, не разрывая пары tool call/result.

    Сырой текст отдельно сохраняет вызывающий код для аудита; в следующем
    контексте модель должна видеть опубликованные факты, а не отвергнутый черновик.
    """
    result = list(messages)
    # Не возвращаем в следующий контекст неподтверждённые вступления перед tools.
    # Сами tool calls и результаты сохраняются; исходный текст хранится в аудите.
    for index, message in enumerate(result):
        if isinstance(message, ModelResponse) and any(
            isinstance(p, ToolCallPart) for p in message.parts
        ):
            result[index] = replace(
                message, parts=[p for p in message.parts if not isinstance(p, TextPart)]
            )
    if (
        result
        and isinstance(result[-1], ModelResponse)
        and not any(isinstance(p, ToolCallPart) for p in result[-1].parts)
    ):
        final = result[-1]
        result[-1] = replace(
            final,
            parts=[p for p in final.parts if not isinstance(p, TextPart)]
            + [TextPart(text)],
            state="complete",
            finish_reason="stop",
            metadata={
                **(final.metadata or {}),
                **policy_metadata,
                "rendered_by_application": True,
            },
        )
    else:
        result.append(
            ModelResponse(
                parts=[TextPart(text)],
                finish_reason="stop",
                metadata={
                    **policy_metadata,
                    "rendered_by_application": True,
                },
            )
        )
    return result


def tool_pairs_complete(messages: list[ModelMessage]) -> bool:
    """Проверить, что восстановление после лимита не оставит незакрытых tool call."""
    calls = Counter(
        (p.tool_name, p.tool_call_id)
        for m in messages
        for p in m.parts
        if isinstance(p, ToolCallPart)
    )
    results = Counter(
        (p.tool_name, p.tool_call_id)
        for m in messages
        for p in m.parts
        if isinstance(p, ToolReturnPart)
    )
    return calls == results
