"""Проверки отдельных подключений с безопасными сообщениями для интерфейса."""

import openai

from src.agent.yandex import YandexSettings, yandex_provider

AI = "ИИ-ассистент"
FIELDS = {
    AI: {
        "YANDEX_AISTUDIO_API_KEY": "API-ключ Yandex AI Studio",
        "YANDEX_AISTUDIO_FOLDER_ID": "Идентификатор каталога",
    },
}
AI_WARNING = "Проверка Qwen4 выполняет один платный запрос к Yandex AI Studio."


def model_settings(values):
    settings = YandexSettings(
        _env_file=None,
        api_key=values.get("YANDEX_AISTUDIO_API_KEY", ""),
        folder_id=values.get("YANDEX_AISTUDIO_FOLDER_ID", ""),
    )
    settings.credentials()
    return settings


async def check_model(values, *, paid=False, transport=None):
    if not paid:
        return AI_WARNING
    try:
        provider, model = yandex_provider(model_settings(values), transport=transport)
        async with provider.client:
            response = await provider.client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": "Ответь ОК."}],
                max_tokens=16,
                temperature=0,
                store=False,
                timeout=20,
            )
        return "Qwen4 доступна." if response.choices else "Не удалось получить ответ."
    except openai.APIStatusError as exc:
        if exc.status_code in (401, 403):
            return "Проверьте ключ, каталог и права на модель."
        if exc.status_code in (402, 429):
            return "Проверьте баланс и лимиты запросов."
        return "Сервис модели недоступен."
    except (ValueError, openai.OpenAIError):
        return "Проверьте параметры модели и сеть."
