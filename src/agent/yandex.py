"""Рабочий клиент Qwen4 для российского API Yandex AI Studio."""

import re

import httpx2
from openai import AsyncOpenAI
from pydantic import Field, SecretStr
from pydantic_ai import RunContext
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings
from pydantic_settings import BaseSettings, SettingsConfigDict

from src.core.config import PROJECT_ROOT

BASE_URL = "https://ai.api.cloud.yandex.net/v1"
COMPLETIONS_URL = f"{BASE_URL}/chat/completions"
MODEL = "qwen4-35b-a3b"
FACT_SELECTION_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "owner_fact_selection",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {"fact_ids": {"type": "array", "items": {"type": "string"}}},
            "required": ["fact_ids"],
            "additionalProperties": False,
        },
    },
}


class YandexConfigurationError(ValueError):
    """Безопасное пояснение о настройках без значений ключа и каталога."""


class YandexSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="YANDEX_AISTUDIO_",
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    api_key: SecretStr = SecretStr("")
    folder_id: str = Field(default="", repr=False)

    def credentials(self) -> tuple[str, str]:
        key = self.api_key.get_secret_value().strip()
        folder = self.folder_id.strip()
        if not key:
            raise YandexConfigurationError("Укажите YANDEX_AISTUDIO_API_KEY в .env.")
        if not re.fullmatch(r"[a-z0-9]{20}", folder) or folder.startswith("aje"):
            raise YandexConfigurationError(
                "Укажите ID каталога в YANDEX_AISTUDIO_FOLDER_ID."
            )
        return key, folder


async def require_ai_studio(request: httpx2.Request) -> None:
    """Разрешить выдачу ключа только закреплённому российскому Chat Completions."""
    if request.method != "POST" or str(request.url) != COMPLETIONS_URL:
        raise YandexConfigurationError(
            "Запрос разрешён только к Chat Completions Yandex AI Studio."
        )


def yandex_provider(
    settings: YandexSettings, *, transport: httpx2.AsyncBaseTransport | None = None
) -> tuple[OpenAIProvider, str]:
    """Создать клиент без повторных платных запросов и внешних перенаправлений."""
    key, folder = settings.credentials()
    from src.agent.budget import active

    budget = active.get()
    from src.chat.events import progress
    from src.core.timing import begin, received

    async def notify(request):
        progress.get()("Ожидаю ответ Qwen4…")
        await begin(request)

    hooks = {
        "request": [require_ai_studio, notify],
        "response": [received("model_http")],
    }
    if budget:
        hooks["request"].append(budget.before)
        hooks["response"].append(budget.after)
    return OpenAIProvider(
        openai_client=AsyncOpenAI(
            api_key=key,
            project=folder,
            base_url=BASE_URL,
            max_retries=0,
            default_headers={"x-data-logging-enabled": "false"},
            http_client=httpx2.AsyncClient(
                transport=transport,
                trust_env=False,
                follow_redirects=False,
                event_hooks=hooks,
            ),
        )
    ), f"gpt://{folder}/{MODEL}"


def request_settings(context: RunContext[None]) -> ModelSettings:
    """После успешного чтения снимка выбрать факты в структурированном ответе."""
    from src.reports.owners.grounding import owner_parts
    from src.reports.owners.summary import OwnerReportView

    body = {"store": False}
    if parts := owner_parts(context.messages[-1:]):
        content = parts[-1].content
        view = (
            OwnerReportView.model_validate_json(content)
            if isinstance(content, str)
            else OwnerReportView.model_validate(content)
        )
        if view.clarification_required or (view.run and view.run.status == "ready"):
            body |= {"response_format": FACT_SELECTION_FORMAT, "tool_choice": "none"}
    return {"temperature": 0, "extra_body": body}
