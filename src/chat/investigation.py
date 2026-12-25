"""Выполнить проверяемое поручение теми же инструментами, что доступны агенту."""

from pydantic import validate_call
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from src.chat.dialogue import focus_for
from src.chat.intents import current
from src.chat.plan import LABELS, arguments, build
from src.reports.owners.grounding import POLICY, owner_answer
from src.tools.working_owners import working_chat_tools


async def investigate(runtime, history, status):
    intent = current.get()
    _, forecast = focus_for(history)
    plan = build(intent, runtime.tools.names, forecast)
    if not plan:
        return None
    jobs = plan.steps
    registry = runtime.tools
    messages = [ModelRequest(parts=[UserPromptPart(intent.prompt)])]
    result = []
    ident = None
    view = None
    count = 0
    from src.chat.events import progress
    from src.tools.calendar import PeriodIssue

    offset = plan.completed
    for step, name in enumerate(jobs[offset:], offset + 1):
        title = LABELS[name]
        progress.get()(f"Шаг {step} из {len(jobs)} · {title}")
        args = arguments(name, intent)
        if (name == "plan_products" and step > offset + 1) or (
            name == "check_stock"
            and step > offset + 1
            and jobs[step - 2] == "analyze_products"
        ):
            if not ident or not view.forecast_ref:
                result.append(
                    "Выпуск не рассчитан. Нужен подтверждённый прогноз товара."
                    if name == "plan_products"
                    else "Для проверки запасов нужен подтверждённый прогноз товара."
                )
                break
            registry = working_chat_tools(runtime, (ident,), view.forecast_ref)
        funcs = {d.name: d.function for d in registry.definitions}
        call = ToolCallPart(name, args)
        from src.core.timing import duration

        with duration("tools"):
            view = await validate_call(funcs[name])(**args)
        if view.run:
            if (ident and ident != view.run.id) or (
                intent.period and not intent.period.matches(view.run.period)
            ):
                raise PeriodIssue("Разные версии исследования")
            if any(not f.source_refs for f in view.facts):
                raise PeriodIssue(
                    "Нет оснований для части показателей. Проверьте версию отчёта."
                )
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
            if step > offset + 1 and view.run and "\n\n" in section:
                section = section.split("\n\n", 1)[1]
            section = f"**{title}**\n\n" + section
        result.append(section)
        count += answer.fact_count
        if (
            view.clarification_required
            or not view.run
            or view.run.status != "ready"
            or not view.facts
        ):
            if len(jobs) > 1:
                result.append(
                    "Выполнение приостановлено. Осталось шагов — "
                    + str(len(jobs) - plan.completed)
                    + "."
                )
            break
        plan.completed = step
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
        status.execution = plan.model_dump(mode="json")
        status.grounding_policy = POLICY
        status.grounding_status = (
            "partial"
            if count and plan.completed < len(jobs)
            else "grounded"
            if count
            else "abstained"
        )
        status.fact_count = count
        status.owner_report_id = ident
        status.finish_reason = "stop"
    return text
