"""Выполнить проверяемое поручение теми же инструментами, что доступны агенту."""

from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from src.chat.intents import current
from src.reports.owners.grounding import POLICY, owner_answer
from src.tools.analysis import tasks


async def investigate(runtime, history, status):
    intent = current.get()
    jobs = tasks(intent)
    if not jobs:
        return None
    funcs = {d.name: d.function for d in runtime.tools.definitions}
    messages = [ModelRequest(parts=[UserPromptPart(intent.prompt)])]
    result = []
    ident = None
    count = 0
    for name in jobs:
        call = ToolCallPart(name, {})
        view = await funcs[name]()
        if view.run:
            if ident and ident != view.run.id:
                raise ValueError("Разные версии исследования")
            ident = view.run.id
        messages.extend(
            [
                ModelResponse(parts=[call]),
                ModelRequest(
                    parts=[
                        ToolReturnPart(
                            name,
                            view.model_dump(mode="json"),
                            tool_call_id=call.tool_call_id,
                        )
                    ]
                ),
            ]
        )
        answer, _ = owner_answer(messages, '{"fact_ids":[]}', enabled=True)
        result.append(answer.text)
        count += answer.fact_count
    text = "\n\n".join(result)
    messages.append(
        ModelResponse(
            parts=[TextPart(text)],
            metadata={"owner_report_id": ident, "owner_grounding_policy": POLICY},
        )
    )
    history.extend(messages)
    if status is not None:
        status.grounding_policy = POLICY
        status.grounding_status = "grounded" if count else "abstained"
        status.fact_count = count
        status.owner_report_id = ident
        status.finish_reason = "stop"
    return text
