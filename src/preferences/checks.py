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


ONEC = "1С"
FIELDS[ONEC] = {
    "ONEC_ODATA_WEB_URL": "HTTPS-адрес публикации",
    "ONEC_ODATA_USERNAME": "Логин",
    "ONEC_ODATA_PASSWORD": "Пароль",
}


def onec_settings(values):
    from src.integrations.onec.odata import ODataSettings

    config = ODataSettings(
        _env_file=None,
        enabled=True,
        ONEC_ODATA_WEB_URL=values.get("ONEC_ODATA_WEB_URL", ""),
        ONEC_ODATA_USERNAME=values.get("ONEC_ODATA_USERNAME", ""),
        ONEC_ODATA_PASSWORD=values.get("ONEC_ODATA_PASSWORD", ""),
    )
    config.endpoint()
    if not config.username.get_secret_value() or not config.password.get_secret_value():
        raise ValueError("Заполните логин и пароль 1С.")
    return config


async def check_onec(values, *, transport=None):
    """Проверить минимальную проекцию каждого документа без сохранения строк."""
    from src.integrations.onec.odata import (
        ASSEMBLY_FIELDS,
        ASSEMBLY_RESOURCE,
        DATA_FIELDS,
        RECEIPTS,
        SHIPMENT_FIELDS,
        SHIPMENT_RESOURCE,
        ODataIssue,
        _read_json,
        open_odata_client,
    )

    settings = onec_settings(values)
    url = settings.endpoint()
    sources = [
        ("продажи", RECEIPTS[0], DATA_FIELDS),
        ("возвраты", RECEIPTS[1], DATA_FIELDS),
        ("накладные", SHIPMENT_RESOURCE, SHIPMENT_FIELDS),
        ("производство", ASSEMBLY_RESOURCE, ASSEMBLY_FIELDS),
    ]
    failed = []
    async with open_odata_client(
        settings, url, transport, shipments=True, assemblies=True
    ) as client:
        for label, resource, fields in sources:
            try:
                reply = await _read_json(
                    client,
                    url,
                    resource,
                    {"$format": "json", "$select": ",".join(fields), "$top": "1"},
                )
                if not isinstance(reply.get("value"), list):
                    failed.append(label)
            except ODataIssue as exc:
                if exc.http_status in (401, 403):
                    return "Доступ отклонён. Проверьте пользователя и права чтения."
                failed.append(label)
    return (
        "1С доступна для чтения."
        if not failed
        else "Не удалось прочитать — " + ", ".join(failed)
    )


RASK = "РАСК"
FIELDS[RASK] = {"RASK_API_KEY": "API-ключ РАСК"}


async def check_rask(values, *, transport=None):
    from pydantic import SecretStr

    from src.integrations.marketplaces.rask_api import RaskHttpError
    from src.integrations.marketplaces.rask_data import RaskError
    from src.integrations.marketplaces.rask_live import LiveRask

    try:
        async with LiveRask(
            SecretStr(values.get("RASK_API_KEY", "")), transport=transport
        ) as api:
            sellers = await api.sellers()
    except RaskHttpError as exc:
        if exc.status_code in (401, 403):
            return "РАСК отклонил ключ или доступ к кабинетам."
        if exc.status_code == 429:
            return "Достигнут лимит запросов РАСК."
        return "Сервис РАСК временно недоступен."
    except RaskError as exc:
        if "Соединение" in str(exc):
            return "Не удаётся подключиться к РАСК. Проверьте сеть."
        if "не открывает" in str(exc):
            return "Для этого ключа нет поддерживаемых кабинетов."
        return "Не удалось получить кабинеты. Проверьте подключение и ключ с одним кабинетом на площадку."
    return " · ".join(
        f"{name} — {'доступен' if code in sellers else 'нет доступа'}"
        for code, name in (("wb", "WB"), ("ozon", "Ozon"), ("yandex", "Яндекс Маркет"))
    )


SMTP = "Почта"
FIELDS[SMTP] = {
    "SMTP_HOSTNAME": "SMTP-сервер",
    "SMTP_PORT": "Порт",
    "SMTP_SECURITY": "Защита соединения",
    "SMTP_LOGIN": "Логин SMTP",
    "SMTP_API_KEY": "Пароль SMTP",
    "SMTP_FROM": "Отправитель",
    "SMTP_RECIPIENT": "Получатель по умолчанию",
}


def smtp_settings(values):
    from src.reports.owners.smtp import SmtpSettings, smtp_address

    if values.get("SMTP_RECIPIENT"):
        smtp_address(values["SMTP_RECIPIENT"])
    return SmtpSettings(
        _env_file=None,
        hostname=values.get("SMTP_HOSTNAME", ""),
        port=values.get("SMTP_PORT", "1127"),
        security=values.get("SMTP_SECURITY", "ssl"),
        login=values.get("SMTP_LOGIN", ""),
        api_key=values.get("SMTP_API_KEY", ""),
        SMTP_FROM=values.get("SMTP_FROM", ""),
    )


def check_smtp(values, *, send_test=False):
    from uuid import uuid4

    from src.reports.owners.mail import _header
    from src.reports.owners.smtp import _submit, connect_smtp, smtp_address

    settings = smtp_settings(values)
    if send_test:
        recipient = smtp_address(values.get("SMTP_RECIPIENT", ""))
        message = _header(
            "Проверка почты Сводки", uuid4().hex, settings.sender, recipient
        )
        message.set_content("Проверка отправки из приложения «Сводка».")
        result = _submit(settings, recipient, message.as_bytes())
        return (
            "Тестовое письмо принято."
            if result.status == "sent"
            else "Не удалось подтвердить отправку."
        )
    client = connect_smtp(settings)
    try:
        client.login(
            settings.login.get_secret_value(), settings.api_key.get_secret_value()
        )
    finally:
        client.close()
    return "Авторизация прошла. Письмо не отправлялось."
