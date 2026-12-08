"""Настройки и потоковый обмен с локальным сервером модели."""

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import aclosing
from dataclasses import dataclass
from pathlib import Path

from pydantic import Field, HttpUrl, SecretStr
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_settings import BaseSettings, SettingsConfigDict

from src.agent.factory import build_agent
from src.agent.runtime import create_runtime
from src.memory.context import recent_turns


@dataclass
class ReplyStatus:
    finish_reason: str | None = None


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
) -> AsyncIterator[str]:
    """Сохранить полученный ответ, включая текст, остановленный лимитом токенов."""
    provider = OpenAIProvider(
        base_url=settings.api_url,
        api_key=settings.api_key.get_secret_value(),
    )
    runtime = create_runtime()

    async with provider.client:
        agent = build_agent(
            OpenAIChatModel(settings.model, provider=provider),
            runtime,
            max_tokens=settings.max_tokens,
            timeout_seconds=settings.timeout_seconds,
        )

        async with agent.run_stream(
            prompt,
            message_history=recent_turns(history, runtime.settings.history_turns),
            timeout=settings.timeout_seconds,
        ) as result:
            received_text = False
            async for chunk in result.stream_text(delta=True):
                if chunk:
                    received_text = received_text or bool(chunk.strip())
                    yield chunk
            if not received_text:
                raise ValueError("Модель не вернула текст ответа")
            finish_reason = result.response.finish_reason
            # Ограничиваем контекст модели, но сохраняем всю историю диалога.
            completed_history = [*history, *result.new_messages()]
    history[:] = completed_history

    if status is not None:
        status.finish_reason = finish_reason


def stream_reply_sync(
    prompt: str,
    history: list[ModelMessage],
    settings: ChatSettings,
    *,
    status: ReplyStatus | None = None,
) -> Iterator[str]:
    """Мост в Streamlit: весь async-поток потребляет одна задача и один контекст."""
    with asyncio.Runner() as runner:
        events: asyncio.Queue[str | Exception | None] = asyncio.Queue(maxsize=16)

        async def produce() -> None:
            try:
                async with aclosing(
                    stream_reply(prompt, history, settings, status=status)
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
