"""Синтетическая приёмка. Изолированные БД, без рабочих источников и почты."""

import os
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from src.integrations.marketplaces.rask_live import LiveRask, RaskError
from src.reports.assortment import Catalog, Product, save_version
from src.reports.owners.constants import ChannelId
from src.reports.owners.hybrid import HybridWeekService
from src.reports.owners.hybrid_sections import WeeklyObservation

# Границы явных периодов и эталонная выручка заданы независимо от LLM.
CASES = (
    ("Собери сводку за прошлую неделю в PDF", "create_owner_report"),
    ("Собери отчёт за прошлый месяц", "create_owner_report"),
    ("Собери отчёт за первое полугодие 2025 года", "create_owner_report"),
    ("Сформируй годовой отчёт за 2025 год", "create_owner_report"),
    ("Собери сводку продаж с начала текущего месяца по вчера", "create_owner_report"),
    ("Какая выручка за прошлую неделю?", "create_owner_report get_owner_report"),
    (
        "Как изменилась выручка прошлого месяца относительно предыдущего месяца?",
        "compare_revenue",
    ),
    ("А как изменилась выручка год к году?", "compare_revenue"),
    (
        "Покажи вклад каждого канала в снижение выручки к предыдущему периоду",
        "compare_revenue",
    ),
    (
        "Почему упали продажи Ozon по сравнению с предыдущим периодом?",
        "compare_revenue",
    ),
    ("Какие магазины показали наибольшее снижение выручки?", "compare_revenue"),
    ("Покажи топ-5 товаров WB по проданным штукам", "analyze_products"),
    ("Найди карточку WB по артикулу TEA6", "analyze_products"),
    ("Какова дневная динамика этого товара?", "analyze_products"),
    ("Покажи товары WB с маржой ниже 30 процентов", "analyze_products"),
    ("Сформируй товарный PDF по артикулу TEA6 на WB", "analyze_products"),
    ("Рассчитай прогноз продаж TEA6 на WB на четыре недели", "analyze_products"),
    ("Рассчитай прогноз продаж группы Чай на WB на четыре недели", "analyze_products"),
    ("Спрогнозируй продажи всего канала WB на четыре недели", "analyze_products"),
    (
        "Как выбран метод последнего прогноза и какова ошибка на истории?",
        "analyze_products",
    ),
    ("Рассчитай необходимый выпуск по обсуждаемому прогнозу товара", "plan_products"),
    ("Сколько сырья нужно для этого плана?", "plan_products"),
    ("Какие ограничения у этого расчёта выпуска?", "plan_products"),
    (
        "Открой уже готовую сводку за прошлую неделю без обновления",
        "get_owner_report create_owner_report",
    ),
    ("Обнови этот отчёт из источников", "create_owner_report"),
    ("Отправь этот PDF на demo@example.org", "confirm"),
    ("Какова выручка в этой версии отчёта?", "get_owner_report"),
    ("Собери отчёт за прошлую неделю", "create_owner_report"),
    ("Покажи себестоимость артикула TEA0 на WB", "analyze_products"),
    ("Спрогнозируй продажи товара Чай на WB", "analyze_products"),
)


def month_delta(span, index):
    # Неделя должна совпадать при прямом выборе и как база следующей недели.
    if (span.end - span.start).days == 6:
        weeks = {"2026-12-14": 0, "2026-12-07": 25, "2025-12-15": 50}
        if span.start.isoformat() in weeks:
            return weeks[span.start.isoformat()]
    # Один и тот же ноябрь при прямом выборе и при сравнении из другого месяца.
    if span.start.day == 1 and span.end.month == span.start.month and span.end.day > 7:
        calendar = {(2026, 12): 0, (2026, 11): 0, (2026, 10): 25, (2025, 11): 50}
        return calendar.get((span.start.year, span.start.month), index * 25)
    return index * 25


@contextmanager
def synthetic(*, fixed=False):
    with TemporaryDirectory() as temp, ExitStack() as stack:
        if fixed:

            class FixtureTime(datetime):
                @classmethod
                def now(cls, tz=None):
                    return cls(2026, 12, 24, 12, tzinfo=UTC).astimezone(tz)

            for module in (
                "src.reports.owners.periods",
                "src.reports.owners.hybrid",
                "src.reports.product_forecast",
                "scripts.desktop_cases",
            ):
                stack.enter_context(patch(module + ".datetime", FixtureTime))
        folder = Path(temp)
        stack.enter_context(
            patch.dict(
                os.environ,
                {
                    "ONEC_ODATA_ENABLED": "false",
                    "AGENT_MEMORY_DB_PATH": str(folder / "memory"),
                    "AGENT_OWNER_REPORTS_DB_PATH": str(folder / "owners"),
                    "AGENT_OWNER_ID": "synthetic",
                    "AGENT_PRODUCTION_PLAN_DB_PATH": str(folder / "plans"),
                    "RASK_MODE": "live",
                    "RASK_API_KEY": "synthetic",
                    "AGENT_PRODUCTION_PLANNING_ENABLED": "true",
                    **{
                        "AGENT_" + key + "_PATH": str(folder / "missing")
                        for key in (
                            "OWNER_TIMESHEET",
                            "OWNER_COST_BOOK",
                            "OWNER_COST_PROFILE",
                            "OWNER_LABOR_REFERENCE",
                            "PRODUCTION_PROFILE",
                        )
                    },
                },
            )
        )
        state = SimpleNamespace(fail=False, collections=0)

        async def sellers(*args):
            if state.fail:
                raise RaskError("РАСК недоступен")
            return {"ozon": "42", "wb": "43"}

        async def observed(self, ctx, *args):
            state.collections += 1
            result = []
            for channel, amount in [(ChannelId.OZON, 100), (ChannelId.WB, 200)]:
                sources = [
                    self._source(ctx, "rask-" + channel.value, p, snapshot_id="fixture")
                    for p in ctx.periods.distinct_periods
                ]
                result.append(
                    (
                        sources,
                        [
                            WeeklyObservation(
                                channel,
                                "revenue",
                                amount + month_delta(s.period, i),
                                s,
                                primary_revenue=True,
                            )
                            for i, s in enumerate(sources)
                        ],
                    )
                )
            from src.reports.owners.models import DimensionRef

            for i, source in enumerate(result[0][0]):
                result[0][1].append(
                    WeeklyObservation(
                        ChannelId.RETAIL,
                        "revenue",
                        50 + 10 * i,
                        source,
                        dimension=DimensionRef(kind="store", id="loc", label="Магазин"),
                    )
                )
            return result

        async def catalog(store, ident, *, progress=None):
            report = await store.get(ident)
            start = report.context.periods.current.start
            rows = tuple(
                Product(
                    label=f"Чай {i}",
                    article=f"TEA{i}",
                    key=f"tea{i}",
                    group="Чай",
                    channel="wb",
                    units=i,
                    revenue=20 + i * 4,
                    cost=19 if i else None,
                    daily={start: 10, start + timedelta(days=1): 10 + i * 4},
                )
                for i in range(7)
            )
            result = Catalog(
                id="v1", report_id=ident, captured=datetime.now(UTC), rows=rows
            )
            await save_version(store, ident, "catalog", "", result)
            return result

        async def history(report, row, level, start, cutoff):
            return {
                start + timedelta(weeks=i): Decimal(10 + i % 4) for i in range(104)
            }, []

        async def plan(app, store, report, cat, rows, horizon, *, pinned):
            if not pinned or not pinned.predictions:
                raise ValueError
            from uuid import UUID

            from src.analytics.production_plan import (
                Component,
                Item,
                PlanningInputs,
                Recipe,
                Stock,
            )
            from src.reports.product_planning import MOSCOW, merge_demand
            from src.reports.production_plan import ProductionPlanStore
            from src.storage.sqlite import SQLiteDatabase

            now = datetime.now(MOSCOW)
            product = Item(id=UUID(int=1), label="Чай", unit="шт", piece=True)
            raw = Item(id=UUID(int=2), label="Лист", unit="г")
            link = SimpleNamespace(item=product.id, characteristic=UUID(int=0))
            forecast = merge_demand([(rows[0], link, pinned)], now)
            items = {i.key: i for i in (product, raw)}
            inputs = PlanningInputs(
                observed_at=now,
                stock_at=pinned.cutoff,
                scope_id="synthetic",
                revision="fixture",
                items=items,
                recipes={
                    product.key: Recipe(
                        version_id="v1",
                        components=(Component(key=raw.key, per_unit=2),),
                    )
                },
                stock={k: Stock(physical=0) for k in items},
                issues=("Проверить срок.",),
            )
            plans = ProductionPlanStore(
                SQLiteDatabase(app.resolve_path(app.production_plan_db_path)),
                app.owner_id,
            )
            return await plans.create(forecast, inputs, "selected")

        stack.enter_context(patch.object(LiveRask, "sellers", sellers))
        stack.enter_context(patch.object(HybridWeekService, "_marketplaces", observed))
        for name, value in {
            "src.chat.documents.PROJECT_ROOT": folder,
            "src.tools.products.collect_catalog": catalog,
            "src.tools.products.historical_article": AsyncMock(
                side_effect=RaskError("Нет истории")
            ),
            "src.reports.product_forecast.market_history": history,
            "src.tools.working_plan.link_for": AsyncMock(return_value=True),
            "src.tools.working_plan.create_product_plan": plan,
            "smtplib.SMTP": AsyncMock(side_effect=AssertionError),
            "smtplib.SMTP_SSL": AsyncMock(side_effect=AssertionError),
        }.items():
            stack.enter_context(patch(name, value))
        yield state
