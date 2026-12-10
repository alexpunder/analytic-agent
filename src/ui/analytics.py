"""Показ источника и полноты из результатов инструментов, без сетевых вызовов."""

import json
from typing import Any

import streamlit as st
from pydantic import ValidationError
from pydantic_ai.messages import ModelMessage, ToolReturnPart

from src.integrations.wildberries.models import WBDataset

KINDS = {
    "finance": "Финансовые операции",
    "reports": "Реестр отчётов",
    "report_details": "Детализация отчёта",
    "orders": "Заказы",
    "sales": "Продажи и возвраты",
}
STATUSES = {
    "complete": "Загрузка завершена",
    "partial": "Загрузка не завершена",
    "unavailable": "Данные недоступны",
}


def collect_wb_results(messages: list[ModelMessage]) -> list[dict[str, Any]]:
    """Сохранить только метаданные WB-наборов текущего ответа, без сырых выгрузок."""
    results: dict[str, dict[str, Any]] = {}
    for message in messages:
        for part in message.parts:
            if not isinstance(part, ToolReturnPart) or part.tool_name not in (
                "get_wb_dataset",
                "get_wb_saved_run",
            ):
                continue
            content = part.content
            if isinstance(content, str):
                try:
                    content = json.loads(content)
                except ValueError:
                    continue
            if part.tool_name == "get_wb_saved_run" and isinstance(content, dict):
                content = content.get("result")
            try:
                dataset = WBDataset.model_validate(content)
            except ValidationError:
                continue
            results[dataset.run_id] = dataset.model_dump(
                mode="json",
                exclude={"aggregates"},
            )
    return list(results.values())


def render_wb_warnings(results: list[dict[str, Any]]) -> None:
    if not results:
        return
    if any(item["mode"] == "mock" for item in results):
        st.warning(
            "Использованы демонстрационные данные WB. Это не показатели вашего магазина."
        )
    incomplete = list(
        dict.fromkeys(
            KINDS[item["kind"]] for item in results if item["status"] != "complete"
        )
    )
    if incomplete:
        st.warning(
            "Данные получены не полностью или недоступны: "
            + ", ".join(incomplete)
            + ". Ответ нельзя считать полным отчётом."
        )


def render_wb_details(results: list[dict[str, Any]]) -> None:
    if not results:
        return
    with st.expander("Данные и детали загрузки", expanded=False):
        st.table(
            [
                {
                    "Набор": KINDS[item["kind"]],
                    "Источник": item["source"],
                    "Период": f"{item['period']['start']} — {item['period']['end']}",
                    "Статус": STATUSES[item["status"]],
                    "Режим": "Демонстрация"
                    if item["mode"] == "mock"
                    else "Рабочий API",
                }
                for item in results
            ]
        )
        for item in results:
            st.caption(
                f"{KINDS[item['kind']]} · Время запуска: {item['retrieved_at']} · "
                f"Часовой пояс отчёта: {item['timezone']} · "
                f"Загружено строк: {item['rows']}, страниц: {item['pages']} · "
                f"Методика: {item['methodology_version']}"
            )
            st.text(f"Идентификатор запуска: {item['run_id']}")
        warnings = dict.fromkeys(
            warning for item in results for warning in item["warnings"]
        )
        for warning in warnings:
            st.text(warning)
        st.caption(
            "Это сведения о данных, использованных в ответе. Открытие блока не обновляет данные."
        )
        st.caption(
            "Загруженные строки могут включать события вне выбранного периода. "
            "Показатели ответа отбираются по дате события."
        )
