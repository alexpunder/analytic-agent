"""Показ источника и полноты из результатов инструментов, без сетевых вызовов."""

import json
from typing import Any

import streamlit as st
from pydantic import ValidationError
from pydantic_ai.messages import ModelMessage, ToolReturnPart

from src.analytics.wb_views import WBAnalyticView
from src.integrations.wildberries.models import WBDataset

KINDS = {
    "finance": "Финансовые операции",
    "reports": "Реестр отчётов",
    "report_details": "Детализация отчёта",
    "orders": "Заказы",
    "sales": "Продажи и возвраты",
    "summary": "Недельная сводка WB",
    "products": "Товарная детализация WB",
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
                "get_wb_summary",
                "get_wb_product_breakdown",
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
            if part.tool_name in ("get_wb_summary", "get_wb_product_breakdown"):
                try:
                    analytic = WBAnalyticView.model_validate(content)
                except ValidationError:
                    continue
                results[analytic.calculation_id] = {
                    "run_id": analytic.calculation_id,
                    "kind": "summary"
                    if part.tool_name == "get_wb_summary"
                    else "products",
                    "mode": analytic.mode,
                    "source": analytic.source,
                    "period": analytic.period.model_dump(mode="json"),
                    "status": analytic.status,
                    "timezone": analytic.timezone,
                    "methodology_version": analytic.methodology_version,
                    "retrieved_at": analytic.calculated_at.isoformat(),
                    "rows": None,
                    "pages": None,
                    "warnings": analytic.warnings,
                    "source_details": [
                        r.model_dump(mode="json") for r in analytic.source_details
                    ],
                }
                continue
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
                    "Статус": "Расчёт завершён"
                    if item["kind"] in ("summary", "products")
                    and item["status"] == "complete"
                    else STATUSES[item["status"]],
                    "Режим": "Демонстрация"
                    if item["mode"] == "mock"
                    else "Рабочий API",
                }
                for item in results
            ]
        )
        for item in results:
            analytic = item["kind"] in ("summary", "products")
            timing = "Время расчёта" if analytic else "Время запуска"
            volume = (
                f"Загружено строк: {item['rows']}, страниц: {item['pages']} · "
                if item["rows"] is not None
                else ""
            )
            st.caption(
                f"{KINDS[item['kind']]} · {timing}: {item['retrieved_at']} · "
                f"Часовой пояс отчёта: {item['timezone']} · "
                f"{volume}"
                f"Методика: {item['methodology_version']}"
            )
            st.text(f"Идентификатор запуска: {item['run_id']}")
            for source in item.get("source_details", []):
                st.text(
                    f"{KINDS[source['kind']]}: {source['run_id']} · начало загрузки: {source['retrieved_at']} · {source['status']}"
                )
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
