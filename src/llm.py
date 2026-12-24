"""Настройки чата и проверенная публикация ответов по результатам инструментов."""

import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace

from pydantic import Field
from pydantic_ai import capture_run_messages
from pydantic_ai.exceptions import (
    AgentRunError,
    ModelHTTPError,
    OutputTokenLimitExceeded,
)
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    UserPromptPart,
)
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.usage import UsageLimits
from pydantic_settings import BaseSettings, SettingsConfigDict

from src.agent.factory import build_agent
from src.agent.grounding import OWNER_TOOLS, tool_pairs_complete, with_grounded_response
from src.agent.runtime import create_runtime
from src.agent.yandex import YandexSettings, request_settings, yandex_provider
from src.core.config import PROJECT_ROOT
from src.memory.context import recent_turns
from src.reports.demand_forecast import PLAN_TOOL_NAME as PRODUCTION_PLAN_TOOL
from src.reports.demand_forecast import POLICY as FORECAST_POLICY
from src.reports.demand_forecast import (
    TOOL_NAME as FORECAST_TOOL,
)
from src.reports.demand_forecast import (
    build_forecast_answer,
    forecast_parts,
    is_forecast_request,
)
from src.reports.owners.discussion import (
    DISCUSSION_INSTRUCTIONS,
    FORECAST_DISCUSSION_INSTRUCTIONS,
    discussion_tools,
)
from src.reports.owners.grounding import POLICY as OWNER_POLICY
from src.reports.owners.grounding import (
    has_owner_context,
    is_owner_request,
    owner_answer,
    owner_parts,
)
from src.reports.production_plan import is_plan_request
from src.tools.production_plan import verified_plan_reply
from src.tools.working_owners import working_chat_tools


@dataclass
class ReplyStatus:
    finish_reason: str | None = None
    model_finish_reason: str | None = None
    grounding_policy: str | None = None
    grounding_status: str | None = None
    fact_count: int = 0
    model_draft: str | None = None
    owner_report_id: str | None = None
    product_action: dict | None = None
    model_usage: dict[str, int] | None = None
    corrections: int = 0
    procedure: dict | None = None
    execution: dict | None = None


class ChatSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="LLM_",
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    timeout_seconds: float = Field(default=300, gt=0)
    max_tokens: int = Field(default=2048, ge=1)


async def stream_reply(
    prompt: str,
    history: list[ModelMessage],
    settings: ChatSettings,
    *,
    status: ReplyStatus | None = None,
    runtime=None,
    report_id: str | None = None,
    forecast_id: str | None = None,
) -> AsyncIterator[str]:
    """Ответить через AI Studio с обязательной проверкой аналитических фактов.

    В историю попадают только завершённые ходы. Для сохранённого плана
    используем локальный проверенный ответ. Неподтверждённый текст модели
    сохраняется отдельно для аудита.
    """
    from src.reports.owners.focus import forecast_focus, last_view, report_focus

    runtime = runtime or create_runtime()
    focus = report_focus(history)
    if report_id is not None:
        runtime = replace(
            runtime, tools=discussion_tools(runtime, report_id, forecast_id)
        )
    else:
        runtime = replace(
            runtime,
            tools=working_chat_tools(
                runtime, focus, forecast_focus(history, focus[0]) if focus else None
            ),
        )
    if report_id is None:
        from src.chat.intents import current
        from src.chat.investigation import investigate
        from src.skills.routing import select

        names, content = select(runtime, current.get())
        if status is not None:
            status.procedure = {"versions": names, "characters": len(content)}
        if response := await investigate(runtime, history, status):
            yield response
            return
    forecast_available = FORECAST_TOOL in runtime.tools.names
    plan_available = PRODUCTION_PLAN_TOOL in runtime.tools.names
    last_response = next(
        (
            message
            for message in reversed(history)
            if isinstance(message, ModelResponse)
        ),
        None,
    )
    last_plan = (
        (last_response.metadata or {}).get("production_plan_id")
        if last_response
        else None
    )
    if (
        report_id is None
        and (bound := current.get())
        and not bound.period
        and not bound.article
        and not bound.channels
    ):
        last_plan = last_plan or bound.plan_id
    plan_followup = bool(
        last_plan
        and re.search(
            r"сырь|материал|закуп|срок|ограничен|сверк|над[её]ж|риск|по плану|провер|почему.*\d{4}-\d{2}-\d{2}",
            prompt,
            re.I,
        )
    )
    if plan_available and (
        plan_followup or (is_plan_request(prompt) and (last_plan or not focus))
    ):
        result = await verified_plan_reply(runtime.tools, prompt, last_plan)
        policy = "production-plan-evidence-v1"
        metadata = {
            "production_plan_id": result.plan_id,
            "production_plan_policy": policy,
        }
        history.extend(
            (
                ModelRequest(parts=[UserPromptPart(prompt)]),
                ModelResponse(parts=[TextPart(result.text)], metadata=metadata),
            )
        )
        if status is not None:
            status.finish_reason = "stop"
            status.grounding_policy = policy
            status.grounding_status = (
                "source_based" if result.fact_count else "abstained"
            )
            status.fact_count = result.fact_count
        yield result.text
        return
    provider, model = yandex_provider(YandexSettings())
    async with provider.client:
        agent = build_agent(
            OpenAIChatModel(model, provider=provider),
            runtime,
            max_tokens=settings.max_tokens,
            timeout_seconds=settings.timeout_seconds,
            instructions=(
                FORECAST_DISCUSSION_INSTRUCTIONS
                if forecast_id
                else DISCUSSION_INSTRUCTIONS
            )
            if report_id is not None
            else None,
        )

        if focus and report_id is None and hasattr(agent, "instructions"):

            @agent.instructions
            def active_snapshot() -> str:
                return (
                    "В диалоге уже есть активный отчёт. Для продолжения оставь даты, period и report_id пустыми, "
                    "приложение подставит версию автоматически. Обязательно вызови инструмент для нового вопроса. "
                    "При сравнении с предыдущим периодом baseline=previous, даже после вопроса год к году. "
                    "Вклад каждого канала — один вызов compare_revenue detail=channels. "
                    "Причина падения продаж канала — detail=drivers. Обоснование ранее построенного прогноза — analyze_products(action=forecast) без фильтров. "
                    "Для обсуждения выпуска, сырья и ограничений плана вызови plan_products без параметров."
                )

        context = recent_turns(
            history,
            runtime.settings.history_turns,
            exclude_tool_returns=frozenset({"search_memory"}),
        )
        from src.chat.intents import current

        intent = current.get()
        if hasattr(agent, "output_validator"):
            from pydantic_ai import ModelRetry, RunContext

            from src.reports.owners.grounding import valid_choice

            @agent.output_validator
            def validate_selection(ctx: RunContext[None], output: str) -> str:
                view = last_view(ctx.messages[len(context) :])
                if (
                    view
                    and view.facts
                    and not view.show_all
                    and not valid_choice(view, output, allow_empty=bool(report_id))
                ):
                    if status:
                        status.corrections = 1
                    raise ModelRetry(
                        "Верни только JSON fact_ids с одним-тремя существующими ID последнего результата. Не вызывай новые инструменты."
                    )
                return output

        prior_forecast = bool(forecast_parts(context))
        requested_forecast = (
            (forecast_available or prior_forecast) and is_forecast_request(prompt)
        ) or (plan_available and is_plan_request(prompt))
        owner_scope = bool(
            report_id
            or focus
            or has_owner_context(context)
            or is_owner_request(prompt)
            or (
                intent
                and (
                    intent.actions
                    or intent.article
                    or intent.metrics
                    or intent.channels
                    or intent.period
                )
            )
            or re.search(
                r"сводк|отч[её]т|выручк|продаж|марж|прибыл|себестоим|прогноз|реализаци|остатк|заказ|возврат|сырь|товар|выпуск|выкуп|чек|расход|производ|канал|маркетплейс|wildberries|ozon|озон|\b(?:wb|вб|1с)\b",
                prompt,
                re.I,
            )
        )
        forecast_scope = requested_forecast or (prior_forecast and not owner_scope)
        chunks = []
        with capture_run_messages() as captured:
            try:

                def current_settings(ctx):
                    from src.chat.events import progress

                    if parts := owner_parts(ctx.messages[len(context) :]):
                        progress.get()("Готовлю ответ по результатам проверки…")
                    options = request_settings(ctx)
                    if parts and status and status.corrections:
                        from src.agent.yandex import FACT_SELECTION_FORMAT

                        options["extra_body"].update(
                            tool_choice="none", response_format=FACT_SELECTION_FORMAT
                        )
                    if (
                        owner_scope
                        and report_id is None
                        and not owner_parts(ctx.messages[len(context) :])
                    ):
                        options["extra_body"]["tool_choice"] = "required"
                    return options

                result = await agent.run(
                    prompt,
                    message_history=context,
                    timeout=max(settings.timeout_seconds, 3600),
                    model_settings=current_settings,
                    usage_limits=UsageLimits(request_limit=5, tool_calls_limit=8),
                )
                new_messages = list(result.new_messages())
                finish_reason = result.response.finish_reason
                chunks.append(result.output)
                if status is not None:
                    usage = result.usage
                    status.model_usage = {
                        "input_tokens": usage.input_tokens,
                        "output_tokens": usage.output_tokens,
                        "requests": usage.requests,
                    }
                owner_scope = owner_scope or bool(owner_parts(new_messages))
                forecast_scope = forecast_scope or bool(forecast_parts(new_messages))
                guarded = owner_scope or forecast_scope
                if not guarded and result.output.strip():
                    yield result.output
            except (AgentRunError, TimeoutError) as exc:
                # После успешного инструмента есть факты даже без текста модели.
                # Восстанавливаем только законченные пары, не незавершённые вызовы.
                new_messages = list(captured[len(context) :])
                owner_scope = owner_scope or bool(owner_parts(new_messages))
                if isinstance(exc, ModelHTTPError) and not owner_parts(new_messages):
                    raise
                forecast_fallback = bool(forecast_parts(new_messages))
                forecast_scope = forecast_scope or forecast_fallback
                if not (owner_scope or forecast_fallback) or not tool_pairs_complete(
                    new_messages
                ):
                    raise
                guarded = True
                finish_reason = (
                    "length" if isinstance(exc, OutputTokenLimitExceeded) else "error"
                )
        draft = "".join(chunks)
        if guarded:
            owner_report_id = None
            if owner_scope:
                answer, owner_report_id = owner_answer(
                    new_messages,
                    draft if finish_reason in (None, "stop") else "",
                    enabled=report_id is not None
                    or bool(OWNER_TOOLS.intersection(runtime.tools.names)),
                    model_failed=finish_reason not in (None, "stop"),
                    discussion=report_id is not None,
                )
            else:
                answer = build_forecast_answer(new_messages)
            raw_response_text = (
                "\n".join(
                    p.content
                    for message in new_messages
                    for p in message.parts
                    if isinstance(message, ModelResponse) and isinstance(p, TextPart)
                )
                or draft
            )
            policy_metadata = {}
            if owner_scope:
                policy_metadata["owner_grounding_policy"] = OWNER_POLICY
                if owner_report_id and owner_report_id in report_focus(new_messages):
                    policy_metadata["owner_report_id"] = owner_report_id
                    if (view := last_view(new_messages)) and view.plan_id:
                        policy_metadata["production_plan_id"] = view.plan_id
            if forecast_scope:
                policy_metadata["demand_forecast_grounding_policy"] = FORECAST_POLICY
            new_messages = with_grounded_response(
                new_messages, answer.text, policy_metadata=policy_metadata
            )
            if status is not None:
                status.model_finish_reason = finish_reason
                status.grounding_policy = answer.policy_version
                status.grounding_status = answer.status
                status.fact_count = answer.fact_count
                status.model_draft = raw_response_text
                status.owner_report_id = owner_report_id
                if (
                    owner_report_id
                    and (view := last_view(new_messages))
                    and view.product_action
                ):
                    status.product_action = view.product_action.model_dump(mode="json")
            finish_reason = "stop"  # Полный ответ приложения, не черновик модели.
            yield answer.text
        elif not draft.strip():
            raise ValueError("Модель не вернула текст ответа")
        # Окно модели не подменяет полную историю; пары инструментов сохранены.
        completed_history = [*history, *new_messages]
    history[:] = completed_history

    if status is not None:
        status.finish_reason = finish_reason
