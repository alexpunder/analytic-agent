"""Локальные данные визуализации. Не входят в контракт инструмента и контекст модели."""

from collections.abc import Callable
from contextvars import ContextVar
from datetime import timedelta

from src.chat.messages import Chart
from src.reports.owners.presentation import CHANNELS
from src.reports.owners.summary import OwnerReportView

# Несколько инструментов могут выполниться в одном ходе, в том числе параллельно.
# Сохраняем только диаграмму для подтверждённого результата, выбранного для ответа.
builders: ContextVar[list[tuple[OwnerReportView, Callable[[], Chart]]] | None] = (
    ContextVar("chart_builders", default=None)
)


def with_chart(view: OwnerReportView, build: Callable[[], Chart]):
    active = builders.get()
    if active is not None:
        active.append((view, build))
    return view


def product_trend(row):
    days = sorted(row.daily)[-10:]
    end = days[-1]
    dates = [
        end - timedelta(days=i)
        for i in reversed(range(min(30, (end - days[0]).days + 1)))
    ]
    name = f"{row.label[:100]} · {row.article[:60]}"
    return Chart(
        title="Выручка товара по дням",
        unit="₽",
        kind="line",
        caption=f"{CHANNELS[row.channel]} · {name}. Последние доступные даты в пределах 30 дней.",
        series={
            "Выручка": {
                d.isoformat(): str(row.daily[d]) if d in row.daily else None
                for d in dates
            }
        },
    )


def product_ranking(rows, metric):
    name, unit = {
        "revenue": ("Выручка", "₽"),
        "units": ("Реализация", "шт."),
        "margin_percent": ("Маржа", "%"),
        "returned": ("Возвраты", "шт."),
        "stock": ("Остаток", "шт."),
    }[metric]
    return Chart(
        title=f"{name} по товарам",
        unit=unit,
        series={
            name: {
                f"{i}. {r.label[:110]} · {r.article[:60]} · {CHANNELS[r.channel]}": str(
                    getattr(r, metric)
                )
                for i, r in enumerate(rows, 1)
            }
        },
        caption="Порядок товаров соответствует списку в ответе.",
    )


def comparison_chart(ordered, old, now, earlier, current):
    return Chart(
        title="Выручка сопоставимых каналов",
        unit="₽",
        caption=f"{earlier.start:%d.%m.%Y} – {earlier.end:%d.%m.%Y} и {current.start:%d.%m.%Y} – {current.end:%d.%m.%Y}",
        series={
            label: {CHANNELS[c]: str(values[c][1].value) for c in ordered}
            for label, values in (("База сравнения", old), ("Выбранный период", now))
        },
    )
