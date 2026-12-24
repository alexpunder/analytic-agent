"""Локальный чат: uv run streamlit run src/main.py."""

import os
import sys
from collections.abc import Iterator
from threading import Lock
from uuid import uuid4

import streamlit as st
from pydantic import ValidationError
from pydantic_ai.exceptions import ModelHTTPError, OutputTokenLimitExceeded, RunTimedOut
from streamlit.runtime import Runtime

from src.agent.runtime import create_runtime
from src.agent.yandex import MODEL, YandexConfigurationError, YandexSettings
from src.core.config import PROJECT_ROOT
from src.llm import ChatSettings, ReplyStatus, stream_reply_sync
from src.reports.chat_charts import collect_chat_charts
from src.reports.report_forecast import QUERY_KEY as REPORT_FORECAST_QUERY
from src.ui.analytics import collect_wb_results, render_wb_details, render_wb_warnings
from src.ui.assortment import PAGE as PRODUCT_PAGE
from src.ui.assortment import render_catalog
from src.ui.chat_charts import render_chat_charts
from src.ui.demand_forecast import PAGE as FORECAST_PAGE
from src.ui.demand_forecast import render_demand_forecast
from src.ui.memory import render_memory_controls, save_conversation
from src.ui.onec_reports import open_odata_report, render_onec_reports
from src.ui.owner_reports import PAGE as OWNER_PAGE
from src.ui.owner_reports import QUERY_KEY as OWNER_QUERY_KEY
from src.ui.owner_reports import open_owner_report, render_owner_reports
from src.ui.production_plan import PAGE as PRODUCTION_PLAN_PAGE
from src.ui.production_plan import render_production_plan
from src.ui.reports import render_wb_reports
from src.ui.tasks import render_task_cards


@st.cache_resource
def inference_lock() -> Lock:
    """Один активный запрос к модели для всех сессий этого процесса."""
    return Lock()


def clear_chat() -> None:
    st.session_state.messages = []
    st.session_state.model_history = []
    st.session_state.conversation_id = str(uuid4())


def limit_warning() -> str:
    return (
        "Достигнут лимит токенов генерации. Ответ может быть неполным. "
        "Нажмите «Продолжить ответ» или увеличьте LLM_MAX_TOKENS в .env."
    )


def main() -> None:
    st.set_page_config(page_title="Analytic Agent", page_icon="💬")

    try:
        settings = ChatSettings()
        runtime = create_runtime()
    except ValidationError:
        st.error("Проверьте настройки в .env: адрес модели, лимиты и параметры памяти.")
        st.stop()

    if settings.uses_yandex:
        from src.ui.workspace import render_workspace

        render_workspace(runtime)
        return

    requested_section = st.session_state.pop("requested_section", None)
    if requested_section:
        st.session_state["app_section"] = requested_section
    elif "app_section" not in st.session_state:
        if st.query_params.get(REPORT_FORECAST_QUERY):
            st.session_state["app_section"] = FORECAST_PAGE
        elif st.query_params.get(OWNER_QUERY_KEY):
            st.session_state["app_section"] = OWNER_PAGE
    page = st.sidebar.radio(
        "Раздел",
        [
            "Чат",
            OWNER_PAGE,
            PRODUCT_PAGE,
            "Отчёты WB",
            "Отчёты 1С",
            FORECAST_PAGE,
            PRODUCTION_PLAN_PAGE,
        ],
        key="app_section",
    )
    if getattr(sys, "frozen", False):
        st.sidebar.button(
            "Открыть папку приложения", on_click=os.startfile, args=(PROJECT_ROOT,)
        )
        if st.sidebar.button("Закрыть «Сводку»"):
            Runtime.instance().stop()
            st.stop()
    if page != FORECAST_PAGE and REPORT_FORECAST_QUERY in st.query_params:
        del st.query_params[REPORT_FORECAST_QUERY]
    if page == OWNER_PAGE:
        render_owner_reports(runtime)
        return
    if OWNER_QUERY_KEY in st.query_params:
        del st.query_params[OWNER_QUERY_KEY]
    if page == PRODUCT_PAGE:
        render_catalog(runtime.settings)
        return
    if page == "Отчёты 1С":
        render_onec_reports(runtime.memory)
        return
    if page == "Отчёты WB":
        render_wb_reports(runtime.settings.owner_id)
        return
    if page == PRODUCTION_PLAN_PAGE:
        render_production_plan(runtime.settings)
        return
    if page == FORECAST_PAGE:
        path = runtime.settings.demand_forecast_path
        render_demand_forecast(
            runtime.settings.resolve_path(path) if path is not None else None,
            settings=runtime.settings,
        )
        return
    if "messages" not in st.session_state:
        clear_chat()
    if "conversation_id" not in st.session_state:
        st.session_state.conversation_id = str(uuid4())
    if report_id := st.session_state.pop("requested_report_discussion", None):
        clear_chat()
        forecast_id = st.session_state.pop("requested_forecast_discussion", None)
        opening = {
            "role": "assistant",
            "content": "Задайте вопрос о показателях выбранной версии отчёта.",
            "owner_report_id": report_id,
            "report_context_id": report_id,
        }
        if forecast_id:
            opening["report_forecast_context_id"] = forecast_id
            opening["content"] = "Задайте вопрос о выбранной версии прогноза спроса."
        st.session_state.messages.append(opening)

    with st.sidebar:
        st.header("Диалог")
        st.caption(
            f"{MODEL} · Yandex AI Studio" if settings.uses_yandex else settings.model
        )
        st.button("Новый диалог", on_click=clear_chat)
        st.caption("Диалоги сохраняются локально. Новый диалог не удаляет старые.")
        render_memory_controls(runtime.memory)

    messages = st.session_state.messages
    active_report = messages[0].get("report_context_id") if messages else None
    active_forecast = (
        messages[0].get("report_forecast_context_id") if messages else None
    )
    if active_report is not None:
        st.title("Обсуждение прогноза" if active_forecast else "Обсуждение отчёта")
    else:
        st.title("Аналитический чат")
        render_task_cards(runtime)

    chat_ready = True
    if settings.uses_yandex:
        try:
            YandexSettings().credentials()
        except YandexConfigurationError as exc:
            st.warning(str(exc))
            st.caption(
                f"Файл настроек чата находится в папке приложения. {PROJECT_ROOT / '.env'}"
            )
            chat_ready = False

    for message_index, message in enumerate(st.session_state.messages):
        with st.chat_message(message["role"]):
            wb_results = message.get("wb_results", [])
            render_wb_warnings(wb_results)
            if wb_results and not message.get("grounding"):
                st.warning(
                    "Архивный текст модели: проверка соответствия показателям к нему не применялась."
                )
            elif (message.get("grounding") or {}).get("status") in (
                "grounded",
                "source_based",
            ):
                st.caption("Данные и подписи показаны по результатам инструментов.")
            if message["content"]:
                st.markdown(message["content"])
            if (action := message.get("product_action")) and message.get(
                "owner_report_id"
            ):
                from src.ui.assortment import render_product_action

                render_product_action(
                    runtime.settings,
                    message["owner_report_id"],
                    action,
                    f"product-{message_index}",
                )
            elif report_id := message.get("owner_report_id"):
                st.button(
                    "Открыть отчёт руководителя",
                    key=f"owner-link-{st.session_state.conversation_id}-{message_index}",
                    on_click=open_owner_report,
                    args=(report_id,),
                )
            if report_id := message.get("onec_odata_report_id"):
                st.button(
                    "Открыть недельный пилот 1С",
                    key=f"onec-link-{st.session_state.conversation_id}-{message_index}",
                    on_click=open_odata_report,
                    args=(report_id,),
                )
                st.button(
                    "Открыть в отчёте ЛПР",
                    key=f"onec-owner-link-{st.session_state.conversation_id}-{message_index}",
                    on_click=open_owner_report,
                    args=(report_id,),
                )
            if message.get("failed"):
                if message.get("token_limit"):
                    st.warning(message.get("error", limit_warning()))
                else:
                    st.error(
                        message.get(
                            "error", "Ответ не завершён. Отправьте вопрос ещё раз."
                        )
                    )
            elif message.get("limited"):
                st.warning(limit_warning())
            if usage := message.get("model_usage"):
                st.caption(
                    f"Токены AI Studio · вход {usage['input_tokens']} · "
                    f"выход {usage['output_tokens']} · запросов {usage['requests']}"
                )
            render_wb_details(wb_results)
            if message["role"] == "assistant" and not message.get("failed"):
                render_chat_charts(
                    message.get("charts", []),
                    key_prefix=f"chat-{st.session_state.conversation_id}-{message.get('id', message_index)}",
                    notes=message.get("chart_notes", []),
                )

    continue_reply = False
    if st.session_state.messages and st.session_state.messages[-1].get("limited"):
        continue_reply = st.button("Продолжить ответ", key="continue_reply")
    prompt = st.chat_input("Напишите сообщение", disabled=not chat_ready)
    if continue_reply:
        prompt = "Продолжи предыдущий ответ с места остановки, не повторяя написанное."
    if prompt is None or not prompt.strip():
        return

    prompt = prompt.strip()
    lock = inference_lock()
    if not lock.acquire(blocking=False):
        st.warning("Модель уже отвечает на другой запрос. Повторите отправку позже.")
        return

    try:
        st.session_state.messages.append({"role": "user", "content": prompt})
        with st.chat_message("user"):
            st.markdown(prompt)

        history = list(st.session_state.model_history)
        history_start = len(history)
        chunks: list[str] = []
        status = ReplyStatus()

        def response_stream() -> Iterator[str]:
            options = {"forecast_id": active_forecast} if active_forecast else {}
            for chunk in stream_reply_sync(
                prompt,
                history,
                settings,
                status=status,
                report_id=active_report,
                **options,
            ):
                chunks.append(chunk)
                yield chunk

        with st.chat_message("assistant"):
            try:
                with st.spinner("Модель готовит ответ…"):
                    response = st.write_stream(response_stream())
            except Exception as exc:
                token_limit = isinstance(exc, OutputTokenLimitExceeded)
                if token_limit:
                    error = (
                        f"Модель исчерпала лимит {settings.max_tokens} токенов "
                        "до формирования текста ответа. Лимит включает размышления. "
                        "Увеличьте LLM_MAX_TOKENS в .env или сократите запрос."
                    )
                elif isinstance(exc, TimeoutError | RunTimedOut):
                    error = (
                        "Истекло время ожидания ответа модели. "
                        "Повторите запрос или увеличьте LLM_TIMEOUT_SECONDS в .env."
                    )
                elif isinstance(exc, YandexConfigurationError):
                    error = str(exc)
                elif settings.uses_yandex and isinstance(exc, ModelHTTPError):
                    error = {
                        401: "AI Studio отклонила API-ключ. Проверьте YANDEX_AISTUDIO_API_KEY в .env.",
                        403: "AI Studio не разрешила запрос. Проверьте каталог и роль сервисного аккаунта.",
                        429: "AI Studio сообщила о лимите. Проверьте квоту и баланс каталога.",
                    }.get(
                        exc.status_code,
                        f"Yandex AI Studio вернула HTTP {exc.status_code}.",
                    )
                else:
                    error = (
                        "Ответ не завершён из-за ошибки запроса или обрыва потока. "
                        "Проверьте готовность модели и настройки API, затем повторите вопрос."
                    )
                st.session_state.messages.append(
                    {
                        "role": "assistant",
                        "content": "".join(chunks),
                        "failed": True,
                        "error": error,
                        "token_limit": token_limit,
                    }
                )
                if token_limit:
                    st.warning(error)
                else:
                    st.error(error)
            else:
                charts, chart_notes = (
                    collect_chat_charts(history[history_start:])
                    if status.grounding_status in {"grounded", "source_based"}
                    else ([], [])
                )
                st.session_state.messages.append(
                    {
                        "role": "assistant",
                        "id": str(uuid4()),
                        "charts": charts,
                        "chart_notes": chart_notes,
                        "content": response,
                        "limited": status.finish_reason == "length",
                        "wb_results": collect_wb_results(history[history_start:]),
                        "grounding": {
                            "policy": status.grounding_policy,
                            "status": status.grounding_status,
                            "fact_count": status.fact_count,
                            "model_finish_reason": status.model_finish_reason,
                        }
                        if status.grounding_policy
                        else None,
                        "model_draft": status.model_draft,
                        "owner_report_id": status.owner_report_id,
                        "product_action": status.product_action,
                        "onec_odata_report_id": status.onec_odata_report_id,
                        "model_usage": status.model_usage,
                    }
                )
                st.session_state.model_history = history
        save_conversation(runtime.memory)
        st.rerun()
    finally:
        lock.release()


if __name__ == "__main__":
    main()
