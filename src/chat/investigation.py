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
from src.tools.analysis import TITLES, tasks


async def investigate(runtime, history, status):
    intent = current.get()
    jobs = tasks(intent)
    funcs = {d.name: d.function for d in runtime.tools.definitions}
    if (
        not jobs
        and intent
        and intent.channel_contribution
        and "compare_revenue" in funcs
    ):
        jobs = ["compare_revenue"]
    if (
        not jobs
        and intent
        and "plan" in intent.actions
        and "forecast" in intent.actions
        and not intent.period
        and "plan_products" in funcs
        and not intent.article
        and not intent.plan_id
    ):
        from src.reports.owners.focus import forecast_focus, report_focus

        focus = report_focus(history)
        if focus and forecast_focus(history, focus[0]):
            jobs = ["plan_products"]
    if (
        not jobs
        and intent
        and intent.uid
        and intent.metrics
        and intent.subject == "product"
        and not intent.pdf
        and not set(intent.actions).intersection({"compare", "recommend"})
        and "analyze_products" in funcs
        and "динамик" not in intent.prompt.lower()
    ):
        jobs = ["analyze_products"]
    if not jobs:
        return None
    messages = [ModelRequest(parts=[UserPromptPart(intent.prompt)])]
    result = []
    ident = None
    count = 0
    from src.chat.events import progress
    from src.tools.calendar import PeriodIssue

    if len(jobs) > 11:
        raise PeriodIssue("Разделите задачу на два запроса.")
    for step, name in enumerate(jobs, 1):
        title = TITLES.get(
            name, "Карточка товара" if name == "analyze_products" else "Выпуск и сырьё"
        )
        progress.get()(f"Шаг {step} из {len(jobs)} · {title}")
        args = (
            {"action": "read", "channel": intent.channel, "query": intent.article}
            if name == "analyze_products"
            else {}
        )
        if name == "compare_revenue":
            args = {"baseline": intent.baseline, "detail": "channels"}
            if intent.period:
                args.update(kind=intent.period.kind, start=intent.period.start)
            if intent.reference:
                args["reference_start"] = intent.reference.start
        call = ToolCallPart(name, args)
        from src.core.timing import duration

        with duration("tools"):
            view = await funcs[name](**args)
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
        section = answer.text
        if len(jobs) > 1:
            if step > 1 and view.run and "\n\n" in section:
                section = section.split("\n\n", 1)[1]
            section = f"**{TITLES[name]}**\n\n" + section
        result.append(section)
        count += answer.fact_count
    text = "\n\n".join(result)
    messages.append(
        ModelResponse(
            parts=[TextPart(text)],
            metadata={
                "owner_report_id": ident,
                "owner_grounding_policy": POLICY,
                "production_plan_id": view.plan_id,
            },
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
