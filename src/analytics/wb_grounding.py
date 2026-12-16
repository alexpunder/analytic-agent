"""Проверяемое представление WB: подписи из каталога, значения из инструментов.

Свободный текст модели не является источником финансовых фактов. Этот модуль
не получает данные и не пересчитывает KPI; форматирование одинаково для RES-001.
"""

import json
import re
from collections import Counter
from dataclasses import dataclass, replace
from decimal import Decimal

from pydantic import ValidationError
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)

from src.analytics.wb_methodology import get_wb_methodology, get_wb_metric_definition
from src.analytics.wb_views import (
    MetricPoint,
    WBMetricLookup,
    WBProductView,
    WBSummaryView,
)
from src.integrations.wildberries.models import WBDataset

POLICY_VERSION = "wb-grounded-v1"
WB_TOOLS = frozenset(
    {
        "get_wb_summary",
        "get_wb_product_breakdown",
        "get_wb_metric_definition",
        "get_wb_dataset",
        "get_wb_saved_run",
    }
)


@dataclass(frozen=True)
class GroundedAnswer:
    text: str
    status: str
    fact_count: int
    policy_version: str = POLICY_VERSION


def is_wb_data_request(prompt: str) -> bool:
    """Включить подтверждение явного запроса показателей WB до первого tool call.

    Это маршрутизация области ответа, не проверка истинности текста по словам.
    Неоднозначные вопросы без бренда покрываются WB-контекстом истории.
    """
    brand = re.search(
        r"(?<!\w)(?:wb|вб)(?!\w)|wildberries|вайлдбер", prompt, re.IGNORECASE
    )
    data = re.search(
        r"заказ|свод|выруч|реализ|продаж|отмен|достав|выкуп|прибыл|расход|марж|товар|сколько|покаж|отч[её]т|показател",
        prompt,
        re.IGNORECASE,
    )
    return bool(brand and data)


def wb_parts(messages: list[ModelMessage]) -> list[ToolReturnPart]:
    """Выбрать только реальные возвраты WB-инструментов, без текста пользователя/LLM."""
    return [
        p
        for m in messages
        for p in m.parts
        if isinstance(p, ToolReturnPart) and p.tool_name in WB_TOOLS
    ]


def has_wb_context(messages: list[ModelMessage]) -> bool:
    """Сохранить режим подтверждения при выходе исходных tools за окно истории.

    Метка приложения — режим представления, не доказательство новых фактов и не
    право доступа. Она не передаётся модели и сбрасывается новым диалогом.
    """
    return bool(wb_parts(messages)) or any(
        isinstance(m, ModelResponse)
        and (m.metadata or {}).get("wb_grounding_policy") == POLICY_VERSION
        for m in messages
    )


def _escape(value) -> str:
    value = str(value).replace("\n", " ").replace("\r", " ")[:300]
    return re.sub(r"([\\`*_{}\[\]()#+.!|<>])", r"\\\1", value)


def _number(value, unit, currency=None) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        return "некорректное значение"
    if isinstance(value, Decimal) and not value.is_finite():
        return "некорректное значение"
    if unit == "item":
        if value != int(value):
            return "некорректное количество"
        return f"{int(value):,}".replace(",", " ") + " шт."
    rendered = f"{value:,.2f}".replace(",", " ").replace(".", ",")
    if unit == "percent":
        return rendered + " %"
    suffix = (
        "₽"
        if currency == "RUB"
        else "в валюте статистики кабинета"
        if currency == "account_statistics_currency"
        else _escape(currency or "валюта не определена")
    )
    return f"{rendered} {suffix}" + ("/шт." if unit == "money_per_item" else "")


def _point(point: MetricPoint | None, unit, currency=None) -> str:
    if point is None or point.status != "available" or point.value is None:
        return (
            "не определено"
            if point and point.status == "undefined"
            else "нет подтверждённых данных"
        )
    return _number(point.value, unit, currency)


def _period(period) -> str:
    return f"{period.start:%d.%m.%Y} — {period.end:%d.%m.%Y}"


def _banner(view) -> str:
    mode = (
        "Демонстрационные синтетические данные WB, не данные кабинета."
        if view.mode == "mock"
        else "Данные WB API."
    )
    status = (
        " Данные неполные."
        if view.status == "partial"
        else " Данные недоступны."
        if view.status == "unavailable"
        else ""
    )
    return f"**{mode}{status}** Период: {_period(view.period)} (Москва)."


def _change(current, previous, change, unit, currency=None):
    if (
        not change
        or not current
        or not previous
        or current.status != "available"
        or previous.status != "available"
        or current.value is None
        or previous.value is None
    ):
        return "нет сопоставления"
    absolute = (
        _number(change.absolute, unit, currency)
        if change.absolute is not None
        else "нет сопоставления"
    )
    if unit == "percent" and change.absolute is not None:
        absolute = absolute.removesuffix(" %") + " п.п."
    percent = (
        _number(change.percent, "percent")
        if change.percent is not None
        else "процент не определён"
    )
    return f"{absolute}; {percent}"


def _expenses(examples) -> list[str]:
    if not examples:
        return []
    lines = [
        "",
        "**Примеры исходных сумм расходов, не полный P&L:**",
        "",
        "| Статья | Операция источника | Сумма поля |",
        "| --- | --- | --- |",
    ]
    for item in examples[:10]:
        definition = get_wb_metric_definition(item.metric.id)
        if (
            definition.source != "finance"
            or len(definition.fields) != 2
            or definition.fields[-1] != "currency"
            or item.metric.unit != definition.unit
            or item.metric.currency != item.currency
        ):
            raise ValueError("Неизвестная диагностическая статья")
        value = MetricPoint(
            value=item.metric.value,
            status=item.metric.status,
            reason=item.metric.reason,
        )
        lines.append(
            f"| {_escape(definition.title)} | {_escape(item.operation)} | {_point(value, definition.unit, item.currency)} |"
        )
    return lines


def _summary(view: WBSummaryView) -> tuple[str, int]:
    if view.methodology_version != get_wb_methodology().version:
        raise ValueError("Неизвестная версия методики")
    lines = [
        _banner(view),
        "",
        "| Показатель | Текущая неделя | Предыдущая неделя | Изменение |",
        "| --- | --- | --- | --- |",
    ]
    count = 0
    for metric in view.metrics[:25]:
        definition = get_wb_metric_definition(metric.id)
        if definition.availability == "requires_inputs":
            continue
        if metric.unit != definition.unit:
            raise ValueError("Единица не соответствует каталогу")
        change = _change(
            metric.current,
            metric.previous,
            metric.wow,
            definition.unit,
            metric.currency,
        )
        lines.append(
            f"| {_escape(definition.title)} | {_point(metric.current, definition.unit, metric.currency)} | {_point(metric.previous, definition.unit, metric.currency)} | {change} |"
        )
        count += int(
            metric.current.status == "available" and metric.current.value is not None
        )
    if view.yoy_status != "available":
        lines += [
            "",
            "Сравнение с прошлым годом не получено или недоступно; отсутствие истории не означает нулевые продажи.",
        ]
    else:
        lines += [
            "",
            "| Показатель | Та же ISO-неделя прошлого года | Изменение |",
            "| --- | --- | --- |",
        ]
        for metric in view.metrics[:25]:
            definition = get_wb_metric_definition(metric.id)
            if definition.availability == "requires_inputs":
                continue
            change = _change(
                metric.current,
                metric.year_ago,
                metric.yoy,
                definition.unit,
                metric.currency,
            )
            lines.append(
                f"| {_escape(definition.title)} | {_point(metric.year_ago, definition.unit, metric.currency)} | {change} |"
            )
    lines += _expenses(view.expense_examples)
    if view.unavailable_metrics:
        titles = [
            get_wb_metric_definition(metric.id).title
            for metric in view.unavailable_metrics[:8]
        ]
        lines += [
            "",
            "Недоступные показатели: "
            + "; ".join(_escape(title) for title in titles)
            + ".",
        ]
    lines += [
        "",
        "Заказ без отметки отмены не подтверждает доставку или выкуп. Отношение реализации к заказам недели — ориентир потоков, не когортная конверсия.",
        "Себестоимость, валовая маржа и операционная прибыль без внешних входов недоступны; расходы площадки не являются полным P&L.",
    ]
    if view.currencies_truncated or view.expenses_truncated or view.warnings_truncated:
        lines += [
            "Показано ограниченное представление; часть валют, расходов или предупреждений не включена."
        ]
    return "\n".join(lines), count


def _products(view: WBProductView) -> tuple[str, int]:
    if view.methodology_version != get_wb_methodology().version:
        raise ValueError("Неизвестная версия методики")
    title = (
        "Товары по реализации до СПП среди наблюдаемых финансовых строк"
        if view.ranking_complete
        else "Товары по ID: полнота рейтинга не подтверждена"
    )
    lines = [
        _banner(view),
        "",
        f"**{title}.**",
        "",
        "| Товар WB | Заказанные единицы | Реализация нетто, шт. | Реализация до СПП | Предыдущая неделя |",
        "| --- | --- | --- | --- | --- |",
    ]
    for item in view.products[:10]:
        # Подпись nmId формируется кодом; произвольная label из источника не используется.
        lines.append(
            f"| nmId {item.nm_id} | {_point(item.ordered_units, 'item')} | {_point(item.net_realized_units, 'item')} | {_point(item.revenue_before_spp, 'money', view.currency)} | {_point(item.previous_revenue, 'money', view.currency)} |"
        )
    if not view.products:
        lines += ["Подтверждённая товарная детализация не получена."]
    if view.available_currencies and view.currency is None:
        lines += [
            "Для детализации необходимо выбрать валюту: "
            + ", ".join(_escape(c) for c in view.available_currencies[:10])
            + "."
        ]
    if view.products_truncated or view.unallocated_expenses_truncated:
        lines += ["Показана только часть товаров или примеров расходов."]
    lines += [
        "",
        "Общие расходы без SKU не распределены. Прибыль товаров не рассчитана. Этот список WB не заменяет топ-5 Розницы/ИМ.",
    ]
    lines += _expenses(view.unallocated_expense_examples)
    return "\n".join(lines), sum(
        p.revenue_before_spp.status == "available" for p in view.products[:10]
    )


def _dataset(dataset: WBDataset) -> tuple[str, int]:
    lines = [_banner(dataset)]
    if (
        dataset.kind == "orders"
        and dataset.methodology_version == "wb-source-summary-v1"
    ):
        counts = dataset.aggregates.get("order_counts") or {}
        ids = {
            "orders_total_including_cancelled": "orders_units",
            "cancelled_orders": "cancelled_order_units",
            "orders_without_cancellation": "orders_without_cancellation",
        }
        values = [counts.get(key) for key in ids]
        valid = (
            all(type(v) is int and v >= 0 for v in values)
            and values[0] == values[1] + values[2]
        )
        if dataset.mode == "mock":
            coverage = dataset.mock_coverage
            covered = (
                coverage is not None
                and coverage.start <= dataset.period.start
                and coverage.end >= dataset.period.end
            )
            valid = valid and covered
            if not covered:
                lines += [
                    "Период не подтверждён областью mock-набора. Пустой ответ не означает нулевые реальные продажи."
                ]
        lines += ["", "| Показатель | Значение |", "| --- | --- |"]
        for key, metric_id in ids.items():
            title = get_wb_metric_definition(metric_id).title
            value = (
                _number(counts[key], "item")
                if valid and dataset.status == "complete"
                else "нет подтверждённых данных"
            )
            lines.append(f"| {_escape(title)} | {value} |")
        lines += [
            "Заказы без отметки отмены не подтверждают доставку, исполнение или выкуп."
        ]
        return "\n".join(lines), 3 if valid and dataset.status == "complete" else 0
    lines += [
        "Получен снимок исходного метода. Сырые суммы по операциям не являются готовыми финансовыми KPI; для недельных показателей запросите недельную сводку."
    ]
    return "\n".join(lines), 0


def build_wb_answer(
    messages: list[ModelMessage],
    *,
    prior_wb_context: bool = False,
    prompt: str = "",
    require_confirmation: bool = False,
    wb_available: bool = True,
) -> GroundedAnswer | None:
    """Сформировать WB-ответ только по типизированным возвратам текущего хода.

    Args:
        messages: Новые сообщения агента с ToolReturnPart, не полная история.
        prior_wb_context: История содержит WB-данные или маркер проверенного диалога.
            Без свежего подтверждения свободный аналитический текст не публикуется.
        prompt: Текущий вопрос; точная короткая благодарность допускает фиксированную
            вежливую реплику без новых аналитических утверждений.
        require_confirmation: Явно запрошены WB-показатели; без инструмента нельзя
            публиковать придуманные числа даже в первом ходе.
        wb_available: Наличие WB-инструментов в реестре текущего приложения.

    Returns:
        None для обычного чата. Иначе ответ с версией политики и числом фактов:
        максимум 4 секции, подписи из каталога, null/partial не становятся нулями.
        Не валидирует бизнес-источник заново и не оценивает релевантность выбора
        инструмента; гарантия относится к представлению полученных фактов.
    """
    parts = wb_parts(messages)
    if not parts and not prior_wb_context and not require_confirmation:
        return None
    if not parts and prompt.casefold().strip(" .!\n") in {
        "спасибо",
        "благодарю",
        "понял",
        "ок",
    }:
        return GroundedAnswer("Пожалуйста!", "courtesy", 0)
    sections, facts = {}, 0
    for part in parts:
        try:
            content = (
                json.loads(part.content, parse_float=Decimal)
                if isinstance(part.content, str)
                else part.content
            )
            if part.tool_name == "get_wb_summary":
                view = WBSummaryView.model_validate(content)
                text, count = _summary(view)
                key = (
                    part.tool_name,
                    view.period.start,
                    view.period.end,
                    view.account_id,
                    view.mode,
                )
            elif part.tool_name == "get_wb_product_breakdown":
                view = WBProductView.model_validate(content)
                text, count = _products(view)
                key = (
                    part.tool_name,
                    view.period.start,
                    view.period.end,
                    view.account_id,
                    view.mode,
                )
            elif part.tool_name == "get_wb_metric_definition":
                lookup = WBMetricLookup.model_validate(content)
                if lookup.definition is None:
                    text = "Показатель не найден в справочнике. Его значение не определено."
                else:
                    definition = get_wb_metric_definition(lookup.definition.id)
                    text = (
                        f"**{_escape(definition.title)}.** {_escape(definition.formula)}\n\n"
                        + " ".join(_escape(v) for v in definition.limitations)
                    )
                count, key = (
                    0,
                    (
                        part.tool_name,
                        lookup.definition.id if lookup.definition else "missing",
                    ),
                )
            else:
                if part.tool_name == "get_wb_saved_run":
                    content = (
                        content.get("result") if isinstance(content, dict) else None
                    )
                dataset = WBDataset.model_validate(content)
                text, count = _dataset(dataset)
                key = (part.tool_name, dataset.run_id)
            sections[key] = (text, count)
        except (ValidationError, ValueError, TypeError, KeyError, ArithmeticError):
            sections[(part.tool_name, "invalid")] = (
                "Результат WB не прошёл проверку контракта представления. Подтверждённые показатели для него недоступны.",
                0,
            )
    if not sections:
        return GroundedAnswer(
            ("WB-интеграция сейчас отключена. " if not wb_available else "")
            + "Для нового вывода по WB в этом ходе не получено подтверждение инструментом. Уточните показатель или период; новые значения не сформированы.",
            "unverified",
            0,
        )
    chosen = list(sections.values())[-4:]
    text = "\n\n---\n\n".join(item[0] for item in chosen)
    facts = sum(item[1] for item in chosen)
    if len(sections) > 4:
        text += "\n\nПоказаны только последние четыре результата этого хода."
    return GroundedAnswer(text, "grounded" if facts else "source_based", facts)


def with_grounded_response(
    messages: list[ModelMessage], text: str, *, policy_metadata: dict | None = None
) -> list[ModelMessage]:
    """Сохранить показанный пользователю ответ, не разрывая пары tool call/result.

    Сырой текст отдельно сохраняет вызывающий код для аудита; в следующем
    контексте модель должна видеть опубликованные факты, а не отвергнутый черновик.
    """
    result = list(messages)
    # Не возвращаем в следующий контекст неподтверждённые вступления перед tools.
    # Сами tool calls и результаты сохраняются; исходный текст хранится в аудите.
    for index, message in enumerate(result):
        if isinstance(message, ModelResponse) and any(
            isinstance(p, ToolCallPart) for p in message.parts
        ):
            result[index] = replace(
                message, parts=[p for p in message.parts if not isinstance(p, TextPart)]
            )
    if (
        result
        and isinstance(result[-1], ModelResponse)
        and not any(isinstance(p, ToolCallPart) for p in result[-1].parts)
    ):
        final = result[-1]
        result[-1] = replace(
            final,
            parts=[p for p in final.parts if not isinstance(p, TextPart)]
            + [TextPart(text)],
            state="complete",
            finish_reason="stop",
            metadata={
                **(final.metadata or {}),
                **(
                    policy_metadata
                    if policy_metadata is not None
                    else {"wb_grounding_policy": POLICY_VERSION}
                ),
                "rendered_by_application": True,
            },
        )
    else:
        result.append(
            ModelResponse(
                parts=[TextPart(text)],
                finish_reason="stop",
                metadata={
                    **(
                        policy_metadata
                        if policy_metadata is not None
                        else {"wb_grounding_policy": POLICY_VERSION}
                    ),
                    "rendered_by_application": True,
                },
            )
        )
    return result


def tool_pairs_complete(messages: list[ModelMessage]) -> bool:
    """Проверить, что восстановление после лимита не оставит незакрытых tool call."""
    calls = Counter(
        (p.tool_name, p.tool_call_id)
        for m in messages
        for p in m.parts
        if isinstance(p, ToolCallPart)
    )
    results = Counter(
        (p.tool_name, p.tool_call_id)
        for m in messages
        for p in m.parts
        if isinstance(p, ToolReturnPart)
    )
    return calls == results
