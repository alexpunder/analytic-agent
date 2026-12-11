"""Товарная детализация сохранённых WB-снимков с общей проверкой источников."""

from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

from src.analytics.wb_methodology import (
    get_wb_methodology,
    normalize_finance_contribution,
)
from src.analytics.wb_views import (
    MetricPoint,
    ProductEntry,
    WBProductView,
    WBRunSelection,
    bounded_warnings,
    expense_examples,
    point,
)
from src.analytics.wb_weekly import (
    MOSCOW,
    MetricChange,
    WeekAccumulator,
    compare_metric,
    iso_week_period,
)
from src.integrations.wildberries.summary import KINDS, WBWeeklySummaryService


class ProductAccumulator(WeekAccumulator):
    """Общая дедупликация и проверка страницы плюс ограниченные аккумуляторы SKU."""

    def __init__(self, kind, period):
        super().__init__(kind, period)
        self.products: dict[int, WeekAccumulator] = {}
        self.unallocated = WeekAccumulator(kind, period)
        self.unallocated_rows = 0
        self.unallocated_revenue = False

    def _row(self, row):
        key = (
            (row["reportId"], row["rrdId"])
            if self.kind == "finance"
            else (row["srid"] if self.kind == "orders" else row["saleID"],)
        )
        duplicate = key in self.seen
        super()._row(row)
        if duplicate:
            return
        if self.kind == "finance":
            day = date.fromisoformat(row["rrDate"])
        else:
            moment = datetime.fromisoformat(row["date"])
            day = (
                moment.replace(tzinfo=MOSCOW)
                if moment.tzinfo is None
                else moment.astimezone(MOSCOW)
            ).date()
        if not self.period.start <= day <= self.period.end:
            return
        nm_id = row["nmId"]
        if type(nm_id) is not int or nm_id < 0:
            raise ValueError("Некорректный nmId")
        if nm_id == 0:
            self.unallocated_rows += 1
            self.unallocated.add([row])
            if self.kind == "finance":
                contribution = normalize_finance_contribution(row)
                self.unallocated_revenue |= contribution.revenue_before_spp != 0
            return
        if nm_id not in self.products and len(self.products) >= 2000:
            self.problems.add("product_limit_exceeded")
            return
        child = self.products.setdefault(nm_id, WeekAccumulator(self.kind, self.period))
        child.add([row])


class WBProductService:
    """Ограниченная товарная проекция; не загружает API и не распределяет расходы."""

    def __init__(self, summary: WBWeeklySummaryService):
        self.summary = summary

    async def from_saved(
        self,
        week_start: date,
        sources: WBRunSelection,
        *,
        limit: int = 5,
        nm_id: int | None = None,
        currency: str | None = None,
    ) -> WBProductView:
        """Получить товары и изменения по тем же сохранённым снимкам, что сводка.

        Args:
            week_start: Понедельник завершённой ISO-недели, Europe/Moscow.
            sources: sources из get_wb_summary; run ID текущей/предыдущей недели.
                История year_ago в товарной проекции пока не используется.
            limit: 1–10 строк ответа, по умолчанию 5. Внутренний предел — 2000
                уникальных nmId на источник/неделю; превышение даёт неполноту.
            nm_id: Положительный nmId для одного товара либо None для списка.
            currency: Точная валюта финансовой группы. При нескольких валютах
                обязательна; при одной определяется из данных, без FX-конвертации.

        Returns:
            WBProductView с ограниченным списком, статусами/причинами null,
            mode, версией методики, исходными run ID и ranking_complete.
            Рейтинг относится только к товарам наблюдаемых финансовых строк.
            При неполноте порядок по ID, не доказанный топ по выручке.
            Нет строки товара в периоде — неизвестно, не автоматически ноль.
            Расходы nmId=0 показаны отдельно, не распределяются по товарам.
        """
        if not 1 <= limit <= 10 or (nm_id is not None and nm_id <= 0):
            raise ValueError("limit должен быть 1–10, nm_id положительным")
        today = datetime.now(MOSCOW).date()
        period = iso_week_period(week_start, as_of=today)
        current = await self._read(week_start, sources.current, today)
        previous = (
            await self._read(week_start - timedelta(days=7), sources.previous, today)
            if sources.previous is not None
            else None
        )
        finance_acc, finance_ref = current["finance"]
        currencies = sorted(finance_acc.finance)
        chosen = (
            currency
            if currency is not None
            else currencies[0]
            if len(currencies) == 1
            else None
        )
        reason = None
        if chosen is None:
            reason = (
                "currency_required"
                if len(currencies) > 1
                else finance_ref.reason or "no_financial_currency"
            )
        elif chosen not in currencies:
            reason = "currency_not_observed"
        candidates = set(finance_acc.products)
        candidates = {
            key for key in candidates if chosen in finance_acc.products[key].finance
        }
        if nm_id is not None:
            observed = set().union(*(acc.products for acc, ref in current.values()))
            if previous:
                observed |= set().union(
                    *(acc.products for acc, ref in previous.values())
                )
            candidates = {nm_id} if nm_id in observed else set()
        entries = (
            [self._entry(key, chosen, current, previous) for key in sorted(candidates)]
            if reason is None
            else []
        )
        ranking = (
            reason is None
            and finance_ref.status == "complete"
            and not finance_acc.problems
            and not finance_acc.unallocated_revenue
            and all(e.revenue_before_spp.status == "available" for e in entries)
        )
        if not entries:
            ranking = False
            reason = reason or "product_not_observed"
        if not ranking and reason is None:
            reason = "incomplete_product_ranking"
        if ranking:
            entries.sort(
                key=lambda e: finance_acc.products[e.nm_id].finance[chosen][
                    "revenue_before_spp"
                ],
                reverse=True,
            )
        _, unallocated_groups = finance_acc.unallocated.financial_metrics(finance_ref)
        unallocated_expenses, expenses_truncated = expense_examples(unallocated_groups)
        warnings, warnings_truncated = bounded_warnings(
            (
                ["Демонстрационные синтетические данные, не показатели кабинета."]
                if self.summary.source.settings.mode == "mock"
                else []
            )
            + [
                "Товарная детализация WB не заменяет топ-5 Розницы/ИМ.",
                "Рейтинг только среди товаров финансовых строк; не весь каталог.",
                "Расходы без SKU не распределены. Себестоимость и прибыль недоступны.",
            ]
            + [problem for acc, ref in current.values() for problem in acc.problems]
            + (
                ["Товарная проекция не использует переданные снимки year_ago."]
                if sources.year_ago is not None
                else []
            )
        )
        details = {
            (ref.kind, ref.run_id): ref
            for week in (current, previous)
            if week
            for acc, ref in week.values()
        }
        any_data = any(ref.status != "unavailable" for acc, ref in current.values())
        complete = ranking and all(
            ref.status == "complete" for acc, ref in current.values()
        )
        return WBProductView(
            calculation_id=str(uuid4()),
            calculated_at=datetime.now(UTC),
            mode=self.summary.source.settings.mode,
            account_id=self.summary.source.settings.account_id,
            methodology_version=get_wb_methodology().version,
            period=period,
            status="complete" if complete else "partial" if any_data else "unavailable",
            sources=sources,
            source_details=list(details.values()),
            warnings=warnings,
            warnings_truncated=warnings_truncated,
            currency=chosen,
            available_currencies=currencies,
            ranking_complete=ranking,
            ranking_reason=reason,
            products=entries[:limit],
            total_products_observed=len(candidates),
            products_truncated=len(entries) > limit,
            unallocated_financial_rows=finance_acc.unallocated_rows,
            unallocated_expense_examples=unallocated_expenses,
            unallocated_expenses_truncated=expenses_truncated,
        )

    async def _read(self, start, runs, today):
        result = {}
        period = iso_week_period(start, as_of=today)
        for kind in KINDS:
            acc = ProductAccumulator(kind, period)
            _, reference, _ = await self.summary._read(
                kind, getattr(runs, kind), period, accumulator=acc
            )
            if acc.problems and reference.status == "complete":
                reference = reference.model_copy(
                    update={"status": "partial", "reason": sorted(acc.problems)[0]}
                )
            result[kind] = (acc, reference)
        return result

    def _entry(self, nm_id, currency, current, previous):
        def unknown(reference):
            return MetricPoint(
                value=None,
                status="partial" if reference.status == "partial" else "unavailable",
                reason=reference.reason or "product_not_observed_in_period",
            )

        def money(week):
            acc, reference = week["finance"]
            child = acc.products.get(nm_id)
            return (
                child.financial_metrics(reference)[0].get(currency, {}) if child else {}
            )

        financial = money(current)
        prior = money(previous) if previous else {}
        revenue = financial.get("revenue_before_spp")
        old_revenue = prior.get("revenue_before_spp")
        orders, order_ref = current["orders"]
        child = orders.products.get(nm_id)
        ordered = child.metrics(order_ref)["orders_units"] if child else None
        return ProductEntry(
            nm_id=nm_id,
            label=f"WB nmId {nm_id}",
            ordered_units=point(ordered) if ordered else unknown(order_ref),
            net_realized_units=point(financial["net_realized_units"])
            if financial
            else unknown(current["finance"][1]),
            revenue_before_spp=point(revenue)
            if revenue
            else unknown(current["finance"][1]),
            average_realized_price=point(financial["average_realized_price"])
            if financial
            else unknown(current["finance"][1]),
            previous_revenue=point(old_revenue)
            if old_revenue
            else unknown(previous["finance"][1])
            if previous
            else None,
            revenue_change=compare_metric(revenue, old_revenue)
            if revenue and old_revenue
            else MetricChange(reason="product_history_unavailable")
            if previous
            else None,
        )
