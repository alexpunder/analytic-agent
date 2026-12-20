"""Текст 1С строится по инструментам; черновик LLM не источник чисел и причин."""

import json
import re

from pydantic import ValidationError
from pydantic_ai.messages import ModelResponse, ToolReturnPart

from src.analytics.onec_contracts import METRICS
from src.analytics.onec_shipments import ChannelResult
from src.analytics.wb_grounding import GroundedAnswer
from src.integrations.onec.odata import ODATA_TOOL, ODATA_WEEK_TOOL, ODataReceiptProbe
from src.reports.onec_odata import ODataWeekResult, render_odata_week
from src.tools.onec import OneCToolIssue, RetailView

POLICY = "onec-grounded-v1"
TOOLS = {
    "get_onec_channel_summary",
    "get_onec_retail_summary",
    "get_onec_retail_details",
    "get_onec_metric_definition",
    "get_onec_status",
    ODATA_TOOL,
    ODATA_WEEK_TOOL,
}


def onec_parts(messages):
    """Выбрать настоящие возвраты 1С, а не утверждения в тексте модели."""
    return [
        p
        for m in messages
        for p in m.parts
        if isinstance(p, ToolReturnPart) and p.tool_name in TOOLS
    ]


def has_onec_context(messages):
    """Удерживать режим подтверждения при выходе tools из окна контекста."""
    return bool(onec_parts(messages)) or any(
        isinstance(m, ModelResponse)
        and (m.metadata or {}).get("onec_grounding_policy") == POLICY
        for m in messages
    )


def odata_report_id(messages) -> str | None:
    """Найти ID последнего сохранённого недельного снимка в данном ходе."""
    for part in reversed(onec_parts(messages)):
        if part.tool_name != ODATA_WEEK_TOOL:
            continue
        try:
            result = (
                ODataWeekResult.model_validate_json(part.content)
                if isinstance(part.content, str)
                else ODataWeekResult.model_validate(part.content)
            )
        except ValidationError:
            continue
        if result.report is not None:
            return result.report.report_id
    return None


def is_onec_request(prompt: str) -> bool:
    """Распознать явный запрос данных 1С/УНФ; неоднозначность требует уточнения."""
    return bool(
        re.search(r"(?<!\w)(?:1с|1c|унф|odata)(?!\w)", prompt, re.I)
        and re.search(
            r"выруч|розниц|чек|товар|свод|отч[её]т|прибыл|показател|магазин|продаж|производ|выпуск|отгруз|опт|подключ|возврат",
            prompt,
            re.I,
        )
    )


def _safe(value):
    return re.sub(
        r"([\\`*_{}\[\]()#+.!|<>])", r"\\\1", str(value).replace("\n", " ")[:150]
    )


def render_channel(result: ChannelResult) -> str:
    """Оформить только известные готовые KPI demo-канала без новых вычислений."""
    titles = {
        "revenue": "Нетто-выручка отгрузок",
        "shipment_documents": "Документы отгрузки",
        "average_shipment": "Средняя отгрузка",
        "units": "Нетто-товарные единицы",
        "unique_clients": "Клиенты с отгрузками",
        "revenue_per_client": "Нетто-выручка на клиента с отгрузками",
        "top5_share": "Доля пяти клиентов в положительной нетто-выручке",
        "output_units": "Выпуск",
        "hours": "Рабочие часы",
        "productivity": "Производительность",
        "estimated_labor": "Оценка прямой оплаты труда",
        "cost": "Себестоимость",
        "profit": "Прибыль",
    }
    lines = [
        f"**Канал 1С: {_safe(result.channel)} · {result.period.start} — {result.period.end}**",
        "⚠️ Демонстрационные синтетические данные. Бизнес-профиль не подтверждён.",
        f"Полнота: {result.status}.",
        "| Показатель | Значение |",
        "| --- | ---: |",
    ]
    for key, value in result.metrics.items():
        if key not in titles:
            continue
        shown = (
            value
            if result.status == "complete" and key not in {"cost", "profit"}
            else None
        )
        lines.append(
            f"| {titles[key]} | {shown if shown is not None else 'недоступно'} {_safe(result.units.get(key, '')) if shown is not None else ''} |"
        )
    if result.truncated:
        lines.append("Детализация ограничена пятью строками.")
    if result.areas:
        lines.extend(["**Участки · выпуск**", "| ID | Шт. |", "| --- | ---: |"])
        lines.extend(
            f"| {_safe(area)} | {values.get('output_units') if result.status == 'complete' and values.get('output_units') is not None else 'недоступно'} |"
            for area, values in result.areas.items()
        )
    lines.append(
        f"Источник: `{_safe(result.source_id)}` · снимок `{_safe(result.snapshot_id)}` · версия `{_safe(result.methodology_version)}`."
    )
    lines.extend(_safe(w) for w in result.warnings[:12])
    return "\n\n".join(lines[:3]) + "\n\n" + "\n".join(lines[3:])


def render_retail(view: RetailView) -> str:
    """Показать только значения подтверждённого demo-контракта и подписи каталога."""
    lines = [
        f"**Розница 1С · неделя с {view.week_start:%d.%m.%Y}**",
        "⚠️ Демонстрационные синтетические данные. Это не показатели вашей УНФ.",
        f"Полнота: {view.status}. Бизнес-правила ещё не приняты.",
        "| Показатель | Значение |",
        "| --- | ---: |",
    ]
    for key, definition in METRICS.items():
        point = view.metrics.get(key)
        value = (
            point.value
            if point and view.status == "complete" and key not in {"cost", "profit"}
            else None
        )
        lines.append(
            f"| {definition['title']} | {value if value is not None else 'недоступно'} {definition['unit'] if value is not None else ''} |"
        )
    for label, changes in (
        ("К прошлой неделе", view.wow),
        ("К прошлому году", view.yoy),
    ):
        change = changes.get("revenue", {})
        value = change.get("percent") if view.status == "complete" else None
        lines.append(
            f"{label}, выручка: {str(value) + '%' if value is not None else 'сравнение недоступно'}."
        )
    if view.stores:
        lines += ["**Магазины**", "| ID | Выручка, RUB |", "| --- | ---: |"]
        for store, values in view.stores.items():
            point = values.get("revenue")
            lines.append(
                f"| {_safe(store)} | {point.value if point and view.status == 'complete' and point.value is not None else 'недоступно'} |"
            )
    if view.products:
        lines += ["**Товары goods · нетто-выручка, RUB**"]
        lines += [
            f"- {_safe(key)}: {value}"
            for key, value in view.products.items()
            if view.status == "complete"
        ]
    if view.truncated:
        lines.append("Показана ограниченная детализация.")
    lines.append("Себестоимость, маржа, прибыль и причины отклонений не подтверждены.")
    lines.append(
        f"Расчёт: `{_safe(view.calculation_id)}` · методика `{view.methodology_version}`."
    )
    return "\n\n".join(lines[:3]) + "\n\n" + "\n".join(lines[3:])


def build_onec_answer(messages) -> GroundedAnswer:
    """Создать проверяемый ответ или явную недоступность; не публиковать draft LLM."""
    texts, count, missing_snapshot = [], 0, False
    for part in onec_parts(messages):
        try:
            content = (
                json.loads(part.content)
                if isinstance(part.content, str)
                else part.content
            )
            if hasattr(content, "model_dump"):
                content = content.model_dump(mode="json")
            if isinstance(content, dict) and content.get("kind") == "onec_tool_issue":
                OneCToolIssue.model_validate(content)
                missing_snapshot = True
                continue
            if part.tool_name == ODATA_TOOL:
                probe = ODataReceiptProbe.model_validate(content)
                lines = [
                    f"**Проверка 1С через OData · {probe.day:%d.%m.%Y}**",
                    "Рабочая база, заголовки документов. Полнота относится к выборке "
                    "видимых учётной записи проведённых чеков без пометки удаления.",
                ]
                for label, item in (
                    ("Продажи", probe.sales),
                    ("Возвраты", probe.returns),
                ):
                    if item.documents is None:
                        reason = (
                            f", HTTP {item.http_status}" if item.http_status else ""
                        )
                        lines.append(
                            f"- {label}: недоступно ({item.issue or probe.issue or item.status}{reason})."
                        )
                        continue
                    suffix = (
                        f", сумма заголовков **{item.document_amount_sum} {probe.currency}**"
                        if item.document_amount_sum is not None
                        else ""
                    )
                    lines.append(f"- {label}: документов **{item.documents}**{suffix}.")
                    count += 1 + (item.document_amount_sum is not None)
                if probe.issue == "currency_not_confirmed":
                    lines.append("Суммы скрыты, поскольку валюта не подтверждена.")
                lines.append("Выручка отчёта ЛПР по этому пилоту не рассчитана.")
                texts.append("\n\n".join(lines))
            elif part.tool_name == ODATA_WEEK_TOOL:
                text, facts = render_odata_week(ODataWeekResult.model_validate(content))
                texts.append(text)
                count += facts
            elif part.tool_name == "get_onec_channel_summary":
                result = ChannelResult.model_validate(content)
                texts.append(render_channel(result))
                count += (
                    sum(value is not None for value in result.metrics.values())
                    if result.status == "complete"
                    else 0
                )
            elif part.tool_name in {
                "get_onec_retail_summary",
                "get_onec_retail_details",
            }:
                view = RetailView.model_validate(content)
                texts.append(render_retail(view))
                count += (
                    sum(p.value is not None for p in view.metrics.values())
                    if view.status == "complete"
                    else 0
                )
            elif part.tool_name == "get_onec_metric_definition":
                key = content.get("metric_id") if isinstance(content, dict) else None
                if key in METRICS:
                    texts.append(
                        f"**{METRICS[key]['title']}**: {METRICS[key]['formula']}. Версия demo, не бизнес-эталон."
                    )
            elif part.tool_name == "get_onec_status":
                texts.append(
                    "Аналитика рабочей УНФ не подключена. Доступен только отдельно включённый mock-сценарий; права и профиль базы ещё не проверены."
                )
        except (ValueError, TypeError, ValidationError):
            continue
    return GroundedAnswer(
        text="\n\n".join(texts)
        if texts
        else (
            "Не удалось открыть сохранённый снимок 1С: ID недоступен либо не соответствует каналу/неделе. Показатели не получены. Для нового сбора нужен вызов без snapshot_id; ID нельзя придумывать."
            if missing_snapshot
            else "Не удалось подтвердить показатели 1С инструментом. Проверьте ONEC_ENABLED=true, ONEC_MODE=mock и запросите демо за 2026-11-30. Данные рабочей УНФ не получены."
        ),
        status="grounded" if texts else "unverified",
        fact_count=count,
        policy_version=POLICY,
    )
