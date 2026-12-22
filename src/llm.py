"""Настройки и потоковый обмен с локальным сервером модели."""

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import aclosing
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit

import httpx2
from pydantic import Field, HttpUrl, SecretStr
from pydantic_ai import capture_run_messages
from pydantic_ai.exceptions import AgentRunError, OutputTokenLimitExceeded
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    UserPromptPart,
)
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_settings import BaseSettings, SettingsConfigDict

from src.agent.factory import build_agent
from src.agent.runtime import create_runtime
from src.analytics.onec_grounding import POLICY as ONEC_POLICY
from src.analytics.onec_grounding import (
    build_onec_answer,
    has_onec_context,
    is_onec_request,
    odata_report_id,
    onec_parts,
)
from src.analytics.wb_grounding import POLICY_VERSION as WB_POLICY
from src.analytics.wb_grounding import (
    GroundedAnswer,
    build_wb_answer,
    has_wb_context,
    is_wb_data_request,
    tool_pairs_complete,
    wb_parts,
    with_grounded_response,
)
from src.integrations.onec.odata import LIVE_ODATA_TOOLS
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
    DISCUSSION_TOOL,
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


@dataclass
class ReplyStatus:
    finish_reason: str | None = None
    model_finish_reason: str | None = None
    grounding_policy: str | None = None
    grounding_status: str | None = None
    fact_count: int = 0
    model_draft: str | None = None
    owner_report_id: str | None = None
    onec_odata_report_id: str | None = None


class ChatSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="LLM_",
        env_file=Path(__file__).resolve().parents[1] / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    base_url: HttpUrl | None = None
    port: int = Field(default=8080, ge=1, le=65535)
    model: str = Field(default="qwen3.6-35b-a3b", min_length=1)
    api_key: SecretStr = SecretStr("local")
    timeout_seconds: float = Field(default=300, gt=0)
    max_tokens: int = Field(default=2048, ge=1)

    @property
    def api_url(self) -> str:
        if self.base_url is not None:
            return str(self.base_url).rstrip("/")
        return f"http://127.0.0.1:{self.port}/v1"


async def stream_reply(
    prompt: str,
    history: list[ModelMessage],
    settings: ChatSettings,
    *,
    status: ReplyStatus | None = None,
    report_id: str | None = None,
    forecast_id: str | None = None,
) -> AsyncIterator[str]:
    """Выдать обычный поток либо WB-представление с привязкой к инструментам.

    Args:
        prompt: Новый вопрос пользователя.
        history: Полная история; изменяется только после успешного ответа.
            Окно для модели ограничено целыми ходами, исходная история не обрезается.
        settings: Настройки совместимого API локальной модели и лимитов.
        status: При передаче получает причину завершения, версию WB-политики
            и исходный черновик. Вызывающий код сохраняет аудит отдельно от
            показанного пользователю текста; здесь нет записи в SQLite.
        report_id: Закреплённый снимок для диалога, открытого со страницы отчёта.
        forecast_id: Закреплённая версия прогноза, связанная с этим отчётом.

    Yields:
        Текстовые дельты обычного чата. При WB-возвратах, явном WB-запросе или
        маркере проверенного WB-диалога — одно представление после завершения
        модели; её неподтверждённый текст в поток не попадает. В историю добавляются
        показанный ответ и все пары инструментов. После лимита без текста модель
        может быть заменена представлением уже полученных завершённых WB-фактов.

    Raises:
        ValueError: Модель не вернула текст обычного ответа.
        OutputTokenLimitExceeded: Лимит исчерпан без завершённых новых WB-данных.
        Exception: Ошибка модели/инструмента; неполная история не публикуется.
    """
    runtime = create_runtime()
    if report_id is not None:
        runtime = replace(
            runtime, tools=discussion_tools(runtime, report_id, forecast_id)
        )
    private_onec = bool(LIVE_ODATA_TOOLS.intersection(runtime.tools.names)) or any(
        part.tool_name in LIVE_ODATA_TOOLS for part in onec_parts(history)
    )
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
    if plan_available and (is_plan_request(prompt) or last_plan):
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
    private_discussion = report_id is not None or any(
        part.tool_name == DISCUSSION_TOOL for part in owner_parts(history)
    )
    private_data = (
        private_discussion
        or private_onec
        or forecast_available
        or plan_available
        or bool(forecast_parts(history))
    )
    if private_data and urlsplit(settings.api_url).hostname not in {
        "127.0.0.1",
        "::1",
        "localhost",
    }:
        if private_discussion:
            raise ValueError("Обсуждение отчёта доступно только с локальной моделью")
        raise ValueError(
            "Рабочий пилот 1С разрешён только с локальной моделью"
            if private_onec
            else "Сохранённый прогноз разрешён только с локальной моделью"
        )
    provider = OpenAIProvider(
        base_url=settings.api_url,
        api_key=settings.api_key.get_secret_value(),
        http_client=httpx2.AsyncClient(trust_env=False, follow_redirects=False)
        if private_data
        else None,
    )

    async with provider.client:
        agent = build_agent(
            OpenAIChatModel(settings.model, provider=provider),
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

        context = recent_turns(history, runtime.settings.history_turns)
        prior_wb = has_wb_context(context)
        requested_wb = is_wb_data_request(prompt)
        prior_onec = has_onec_context(context)
        requested_onec = is_onec_request(prompt)
        prior_forecast = bool(forecast_parts(context))
        requested_forecast = (
            (forecast_available or prior_forecast) and is_forecast_request(prompt)
        ) or (plan_available and is_plan_request(prompt))
        owner_scope = (
            report_id is not None
            or is_owner_request(prompt)
            or (
                has_owner_context(context)
                and not (requested_wb or requested_onec or requested_forecast)
            )
        )
        forecast_scope = requested_forecast or (
            prior_forecast and not (owner_scope or requested_wb or requested_onec)
        )
        guarded = (
            owner_scope
            or prior_wb
            or requested_wb
            or prior_onec
            or requested_onec
            or forecast_scope
        )
        chunks = []
        with capture_run_messages() as captured:
            try:
                async with agent.run_stream(
                    prompt,
                    message_history=context,
                    timeout=settings.timeout_seconds,
                ) as result:
                    owner_scope = owner_scope or bool(
                        owner_parts(result.new_messages())
                    )
                    forecast_scope = forecast_scope or bool(
                        forecast_parts(result.new_messages())
                    )
                    guarded = (
                        guarded
                        or owner_scope
                        or forecast_scope
                        or bool(
                            wb_parts(result.new_messages())
                            or onec_parts(result.new_messages())
                        )
                    )
                    async for chunk in result.stream_text(delta=True):
                        if chunk:
                            chunks.append(chunk)
                            if not guarded:
                                yield chunk
                    new_messages = list(result.new_messages())
                    finish_reason = result.response.finish_reason
            except (AgentRunError, TimeoutError) as exc:
                # После успешного инструмента есть факты даже без текста модели.
                # Восстанавливаем только законченные пары, не незавершённые вызовы.
                new_messages = list(captured[len(context) :])
                owner_scope = owner_scope or bool(owner_parts(new_messages))
                forecast_fallback = bool(forecast_parts(new_messages))
                forecast_scope = forecast_scope or forecast_fallback
                legacy_fallback = isinstance(exc, OutputTokenLimitExceeded) and (
                    wb_parts(new_messages) or onec_parts(new_messages)
                )
                if not (
                    owner_scope or forecast_fallback or legacy_fallback
                ) or not tool_pairs_complete(new_messages):
                    raise
                guarded = True
                finish_reason = (
                    "length" if isinstance(exc, OutputTokenLimitExceeded) else "error"
                )
        draft = "".join(chunks)
        if guarded:
            wb_scope = not owner_scope and (
                prior_wb or requested_wb or bool(wb_parts(new_messages))
            )
            onec_scope = not owner_scope and (
                prior_onec or requested_onec or bool(onec_parts(new_messages))
            )
            owner_report_id = None
            if owner_scope:
                answer, owner_report_id = owner_answer(
                    new_messages,
                    draft if finish_reason in (None, "stop") else "",
                    enabled=report_id is not None or runtime.owner_reports is not None,
                    model_failed=finish_reason not in (None, "stop"),
                    discussion=report_id is not None,
                )
            else:
                answer = (
                    build_wb_answer(
                        new_messages,
                        prior_wb_context=prior_wb,
                        prompt=prompt,
                        require_confirmation=requested_wb,
                        wb_available=bool(
                            set(runtime.tools.names)
                            & {"get_wb_dataset", "get_wb_summary"}
                        ),
                    )
                    if wb_scope
                    else None
                )
            onec_answer = build_onec_answer(new_messages) if onec_scope else None
            if onec_answer:
                answer = GroundedAnswer(
                    text=(answer.text + "\n\n" if answer else "") + onec_answer.text,
                    status=onec_answer.status if answer is None else "source_based",
                    fact_count=(answer.fact_count if answer else 0)
                    + onec_answer.fact_count,
                    policy_version=ONEC_POLICY
                    if answer is None
                    else "wb-onec-grounded-v1",
                )
            if forecast_scope:
                forecast_answer = build_forecast_answer(new_messages)
                answer = GroundedAnswer(
                    text=(answer.text + "\n\n" if answer else "")
                    + forecast_answer.text,
                    status=forecast_answer.status if answer is None else "source_based",
                    fact_count=(answer.fact_count if answer else 0)
                    + forecast_answer.fact_count,
                    policy_version=FORECAST_POLICY,
                )
            if answer is None:
                raise ValueError("Нет проверяемого результата WB")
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
            if wb_scope:
                policy_metadata["wb_grounding_policy"] = WB_POLICY
            if onec_scope:
                policy_metadata["onec_grounding_policy"] = ONEC_POLICY
            if owner_scope:
                policy_metadata["owner_grounding_policy"] = OWNER_POLICY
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
                status.onec_odata_report_id = (
                    odata_report_id(new_messages) if onec_scope else None
                )
            finish_reason = "stop"  # Полный ответ приложения, не черновик модели.
            yield answer.text
        elif not draft.strip():
            raise ValueError("Модель не вернула текст ответа")
        # Окно модели не подменяет полную историю; пары инструментов сохранены.
        completed_history = [*history, *new_messages]
    history[:] = completed_history

    if status is not None:
        status.finish_reason = finish_reason


def stream_reply_sync(
    prompt: str,
    history: list[ModelMessage],
    settings: ChatSettings,
    *,
    status: ReplyStatus | None = None,
    report_id: str | None = None,
    forecast_id: str | None = None,
) -> Iterator[str]:
    """Мост в Streamlit: весь async-поток потребляет одна задача и один контекст."""
    with asyncio.Runner() as runner:
        events: asyncio.Queue[str | Exception | None] = asyncio.Queue(maxsize=16)

        async def produce() -> None:
            try:
                options = {"report_id": report_id} if report_id is not None else {}
                if forecast_id is not None:
                    options["forecast_id"] = forecast_id
                async with aclosing(
                    stream_reply(prompt, history, settings, status=status, **options)
                ) as stream:
                    async for chunk in stream:
                        await events.put(chunk)
            except Exception as exc:
                await events.put(exc)
            else:
                await events.put(None)

        producer = runner.get_loop().create_task(produce())
        try:
            while True:
                event = runner.run(events.get())
                if event is None:
                    break
                if isinstance(event, Exception):
                    raise event
                yield event
        finally:
            producer.cancel()
