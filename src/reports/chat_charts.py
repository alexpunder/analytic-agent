"""Ограниченные снимки графиков по завершённым аналитическим tools, без LLM/API."""

import hashlib
import json
from datetime import timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_ai.messages import ToolReturnPart

from src.analytics.contracts import AnalysisPeriod
from src.analytics.onec_shipments import ChannelResult
from src.analytics.wb_methodology import get_wb_metric_definition
from src.analytics.wb_views import WBProductView, WBSummaryView
from src.reports.wb import ChartPoint, ReportChart
from src.tools.onec import RetailView

TOOLS = {
    "get_wb_summary",
    "get_wb_product_breakdown",
    "get_onec_retail_summary",
    "get_onec_retail_details",
    "get_onec_channel_summary",
}


class ChatChart(BaseModel):
    """Компактный JSON для истории; схема не принимает Plotly layout или код."""

    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1] = 1
    chart_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    source: Literal["WB", "Розница 1С", "ИМ 1С", "Опт 1С", "ЗЯ 1С", "Производство 1С"]
    source_id: str = Field(min_length=1, max_length=100)
    source_refs: dict[str, str] = Field(default_factory=dict, max_length=9)
    methodology_version: str = Field(min_length=1, max_length=100)
    period: AnalysisPeriod
    mode: Literal["mock", "live"]
    status: Literal["complete", "partial", "unavailable"]
    horizontal: bool = False
    warnings: tuple[str, ...] = Field(default=(), max_length=12)
    chart: ReportChart

    @model_validator(mode="after")
    def bounded(self):
        if not 1 <= len(self.chart.points) <= 30 or len(self.chart.title) > 250:
            raise ValueError("Превышен размер графика")
        if any(len(p.label) > 300 or len(p.period) > 100 for p in self.chart.points):
            raise ValueError("Превышен размер подписей")
        return self


def _points(values, *, period="Текущая неделя"):
    return [
        ChartPoint(label=str(key)[:300], period=period, value=value, exact=str(value))
        for key, value in list(values)[:10]
        if value is not None
    ]


def _make(
    view, chart, source, source_id, period, *, horizontal=False, refs=None, warnings=()
):
    payload = {
        "source": source,
        "source_id": source_id,
        "period": period.model_dump(mode="json"),
        "chart": chart.model_dump(mode="json"),
        "horizontal": horizontal,
    }
    chart_id = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()
    return ChatChart(
        chart_id=chart_id,
        source=source,
        source_id=source_id,
        source_refs=refs or {},
        period=period,
        chart=chart,
        horizontal=horizontal,
        mode=view.mode,
        status=view.status,
        methodology_version=view.methodology_version,
        warnings=tuple(str(w)[:500] for w in [*warnings, *view.warnings][:12]),
    )


def _wb_summary(view):
    if view.methodology_version != "wb-metrics-v1":
        return None
    for metric_id in ("revenue_before_spp", "orders_units", "net_realized_units"):
        for metric in view.metrics:
            if metric.id != metric_id:
                continue
            points = []
            for label, point in (
                ("Предыдущая неделя", metric.previous),
                ("Текущая неделя", metric.current),
                ("Та же ISO-неделя прошлого года", metric.year_ago),
            ):
                if point and point.status == "available" and point.value is not None:
                    points += _points(
                        [(get_wb_metric_definition(metric_id).title, point.value)],
                        period=label,
                    )
            if not points:
                continue
            definition = get_wb_metric_definition(metric_id)
            chart = ReportChart(
                title=definition.title
                + (f" · {metric.currency}" if metric.currency else ""),
                unit=definition.unit,
                currency=metric.currency,
                points=points,
            )
            refs = {
                f"{name}_{kind}": value
                for name, ids in (
                    ("current", view.sources.current),
                    ("previous", view.sources.previous),
                    ("year_ago", view.sources.year_ago),
                )
                if ids
                for kind, value in ids.model_dump().items()
                if value
            }
            return _make(view, chart, "WB", view.calculation_id, view.period, refs=refs)
    return None


def _wb_products(view):
    if view.methodology_version != "wb-metrics-v1":
        return None
    points = _points(
        [
            (f"nmId {p.nm_id}", p.revenue_before_spp.value)
            for p in view.products
            if p.revenue_before_spp.status == "available"
        ]
    )
    if not points:
        return None
    title = (
        "Товары WB: реализация до СПП"
        if view.ranking_complete
        else "Товары WB по ID · полнота рейтинга не подтверждена"
    )
    return _make(
        view,
        ReportChart(title=title, unit="money", currency=view.currency, points=points),
        "WB",
        view.calculation_id,
        view.period,
        horizontal=True,
        refs={
            key: value
            for key, value in view.sources.current.model_dump().items()
            if value
        },
        warnings=("Показана ограниченная детализация товаров.",)
        if view.products_truncated
        else (),
    )


def _retail(view):
    if view.status != "complete":
        return None
    title, horizontal = "Розница: нетто-выручка", False
    if view.stores:
        title, horizontal = "Магазины: нетто-выручка", True
        points = _points(
            [
                (key, value["revenue"].value)
                for key, value in view.stores.items()
                if "revenue" in value
            ]
        )
    elif view.products:
        title, horizontal = "Товары: нетто-выручка", True
        points = _points(view.products.items())
    else:
        revenue = view.metrics.get("revenue")
        points = _points([("Розница", revenue.value)]) if revenue else []
    if not points:
        return None
    return _make(
        view,
        ReportChart(title=title, unit="money", currency="RUB", points=points),
        "Розница 1С",
        view.calculation_id,
        AnalysisPeriod(start=view.week_start, end=view.week_start + timedelta(days=6)),
        horizontal=horizontal,
        refs=view.sources,
        warnings=("Показана ограниченная детализация.",) if view.truncated else (),
    )


def _channel(view):
    if view.status != "complete":
        return None
    source = {
        "online": "ИМ 1С",
        "wholesale": "Опт 1С",
        "golden_apple": "ЗЯ 1С",
        "production": "Производство 1С",
    }[view.channel]
    if view.channel == "production":
        names = {"candles": "Свечи", "diffusers": "Диффузоры", "gshb": "ГШБ"}
        points = _points(
            [
                (names.get(key, key), values.get("output_units"))
                for key, values in view.areas.items()
            ]
        )
        chart = ReportChart(title="Выпуск по участкам", unit="units", points=points)
    else:
        if len(view.customers) > 1:
            title, values = "Клиенты: нетто-выручка", view.customers.items()
        elif len(view.products) > 1:
            title, values = "Товары: нетто-выручка", view.products.items()
        else:
            title, values = (
                "Нетто-выручка отгрузок",
                [(source, view.metrics.get("revenue"))],
            )
        chart = ReportChart(
            title=title, unit="money", currency="RUB", points=_points(values)
        )
    if not chart.points:
        return None
    return _make(
        view,
        chart,
        source,
        view.snapshot_id,
        view.period,
        horizontal=len(chart.points) > 1,
        refs={"source": view.source_id},
        warnings=("Показана ограниченная детализация.",) if view.truncated else (),
    )


def collect_chat_charts(messages) -> tuple[list[dict], list[str]]:
    """Создать до трёх JSON-снимков только из настоящих возвратов текущего хода.

    Нет API/LLM/чтения SQLite/арифметики метрик; Plotly не попадает в контекст.
    Неполные точки и неподдержанные версии не становятся нулями/графиками.
    Повтор одного результата не дублирует график. Сами снимки сохраняет обычный
    механизм Conversation.messages; графики восстанавливаются без tools.
    """
    cards, notes = {}, []
    for message in messages:
        for part in message.parts:
            if not isinstance(part, ToolReturnPart) or part.tool_name not in TOOLS:
                continue
            try:
                data = (
                    json.loads(part.content)
                    if isinstance(part.content, str)
                    else part.content
                )
                if hasattr(data, "model_dump"):
                    data = data.model_dump(mode="json")
                if part.tool_name == "get_wb_summary":
                    card = _wb_summary(WBSummaryView.model_validate(data))
                elif part.tool_name == "get_wb_product_breakdown":
                    card = _wb_products(WBProductView.model_validate(data))
                elif part.tool_name in {
                    "get_onec_retail_summary",
                    "get_onec_retail_details",
                }:
                    card = _retail(RetailView.model_validate(data))
                elif isinstance(data, dict) and data.get("kind") == "onec_tool_issue":
                    card = None
                else:
                    card = _channel(ChannelResult.model_validate(data))
                if card:
                    cards[(part.tool_name, card.source_id)] = card
                else:
                    notes.append(
                        "Для части результатов нет подтверждённых точек графика; ограничения указаны в ответе."
                    )
            except (ValueError, TypeError, KeyError):
                notes.append(
                    "График результата недоступен: формат или версия данных не поддержаны."
                )
    if len(cards) > 3:
        notes.append(
            "Показаны три графика; остальные результаты доступны в текстовой сводке."
        )
    return [c.model_dump(mode="json") for c in list(cards.values())[:3]], list(
        dict.fromkeys(notes)
    )
