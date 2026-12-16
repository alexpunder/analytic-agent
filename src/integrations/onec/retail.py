"""Отдельный mock-сценарий нормализованной розницы; live намеренно недоступен."""

from datetime import date, datetime, timedelta
from uuid import uuid4

from src.analytics.onec_contracts import RetailDataset, RetailLine, RetailPolicy
from src.analytics.onec_retail import (
    RetailSummary,
    calculate_retail,
    comparable_metrics,
    retail_changes,
)
from src.analytics.wb_weekly import MOSCOW, iso_week_period, year_ago_start
from src.integrations.onec.config import OneCSettings
from src.integrations.onec.store import OneCStore


class RetailService:
    def __init__(self, settings: OneCSettings, owner_id: str):
        self.settings = settings
        self.store = OneCStore(
            settings.database_path, owner_id, settings.database_id, settings.mode
        )

    async def _tables(self, db):
        await db.executescript("""
            CREATE TABLE IF NOT EXISTS onec_retail_sources (
                id TEXT PRIMARY KEY, owner_id TEXT, database_id TEXT, mode TEXT, body TEXT);
            CREATE TABLE IF NOT EXISTS onec_retail_calculations (
                id TEXT PRIMARY KEY, owner_id TEXT, database_id TEXT, mode TEXT, body TEXT);
        """)

    async def save_source(self, dataset: RetailDataset) -> None:
        """Сохранить новый нормализованный mock-снимок в своей области; без сети.

        Args:
            dataset: Не более 10 000 типизированных строк, режим только mock.
        Returns:
            None. Повтор того же ID/содержимого идемпотентен; изменение запрещено.
        Raises:
            ValueError: Чужая область, live либо попытка изменения снимка.
        """
        if (dataset.owner_id, dataset.database_id, dataset.mode) != self.store.scope:
            raise ValueError("Область источника не совпадает")
        async with self.store.connect() as db:
            await self._tables(db)
            await db.execute(
                "INSERT OR IGNORE INTO onec_retail_sources VALUES (?, ?, ?, ?, ?)",
                (dataset.dataset_id, *self.store.scope, dataset.model_dump_json()),
            )
            async with db.execute(
                "SELECT body FROM onec_retail_sources WHERE id=? AND owner_id=? AND database_id=? AND mode=?",
                (dataset.dataset_id, *self.store.scope),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None or row[0] != dataset.model_dump_json():
                raise ValueError("Нельзя изменить источник")
            await db.commit()

    async def get_source(self, dataset_id: str) -> RetailDataset:
        """Прочитать свой нормализованный снимок без API; чужой/неизвестный ID — ошибка."""
        async with self.store.connect() as db:
            await self._tables(db)
            async with db.execute(
                "SELECT body FROM onec_retail_sources WHERE id=? AND owner_id=? AND database_id=? AND mode=?",
                (dataset_id, *self.store.scope),
            ) as cursor:
                row = await cursor.fetchone()
        if row is None:
            raise ValueError("Источник розницы недоступен")
        return RetailDataset.model_validate_json(row[0])

    async def collect(self, week: date, *, include_yoy: bool = False) -> RetailSummary:
        """Создать синтетические снимки и сводку; запросов к REST/LLM нет.

        week — закрытая ISO-неделя в Москве; include_yoy добавляет ту же неделю
        прошлого ISO-года. Новые UUID сохраняются в SQLite. При live или выключенной
        интеграции ValueError: токен не переключает этот сценарий на рабочую УНФ.
        Генератор демонстрационный, поддерживает только 23.11/30.11.2026 и
        соответствующие недели 2025. За пределами — unavailable, не нулевые продажи.
        """
        if not self.settings.enabled or self.settings.mode != "mock":
            raise ValueError(
                "Доступна только явно включённая синтетическая розница; live-маппинга нет"
            )
        today = datetime.now(MOSCOW).date()
        iso_week_period(week, as_of=today)
        weeks = [week, week - timedelta(days=7)]
        if include_yoy and year_ago_start(week):
            weeks.append(year_ago_start(week))
        ids = []
        for start in weeks:
            dataset = demo_dataset(
                start, self.store.scope[0], self.settings.database_id, as_of=today
            )
            await self.save_source(dataset)
            ids.append(dataset.dataset_id)
        return await self.from_saved(
            week, ids[0], ids[1], ids[2] if len(ids) == 3 else None
        )

    async def from_saved(
        self,
        week: date,
        current_id: str,
        previous_id: str | None = None,
        year_ago_id: str | None = None,
        policy: RetailPolicy | None = None,
    ) -> RetailSummary:
        """Посчитать по явным сохранённым ID без сети и сохранить новый расчёт.

        Каждый ID берётся из current/previous/year_ago.source_id прошлой сводки.
        Чужие/неподходящие периоды — ValueError. Возвращает готовые KPI и WoW/YoY,
        отдельное сравнение сопоставимых магазинов только при известных составах.
        Деньги — Decimal; JSON представляет их строкой. Нет live-аналитики.
        """
        today = datetime.now(MOSCOW).date()
        results = []
        for source_id, start in (
            (current_id, week),
            (previous_id, week - timedelta(days=7)),
            (year_ago_id, year_ago_start(week)),
        ):
            if source_id is None:
                results.append(None)
                continue
            if start is None:
                raise ValueError("Нет сопоставимой ISO-недели")
            data = await self.get_source(source_id)
            if data.period != iso_week_period(start, as_of=today):
                raise ValueError("Период источника не совпадает с назначением")
            results.append(calculate_retail(data, start, as_of=today, policy=policy))
        current, previous, year_ago = results
        common, comparable = None, {}
        if (
            year_ago
            and current.active_store_ids is not None
            and year_ago.active_store_ids is not None
        ):
            common = tuple(
                sorted(set(current.active_store_ids) & set(year_ago.active_store_ids))
            )
            if common:
                comparable = retail_changes(
                    comparable_metrics(current, set(common)) or {},
                    comparable_metrics(year_ago, set(common)),
                )
        summary = RetailSummary(
            calculation_id=str(uuid4()),
            owner_id=self.store.scope[0],
            database_id=self.settings.database_id,
            current=current,
            previous=previous,
            year_ago=year_ago,
            wow=retail_changes(current.metrics, previous.metrics if previous else None),
            yoy=retail_changes(current.metrics, year_ago.metrics if year_ago else None),
            comparable_store_ids=common,
            comparable_yoy=comparable,
        )
        async with self.store.connect() as db:
            await self._tables(db)
            await db.execute(
                "INSERT INTO onec_retail_calculations VALUES (?, ?, ?, ?, ?)",
                (summary.calculation_id, *self.store.scope, summary.model_dump_json()),
            )
            await db.commit()
        return summary

    async def get(self, calculation_id: str) -> RetailSummary | None:
        """Прочитать сохранённый расчёт без источников/модели; чужой ID → None."""
        async with self.store.connect() as db:
            await self._tables(db)
            async with db.execute(
                "SELECT body FROM onec_retail_calculations WHERE id=? AND owner_id=? AND database_id=? AND mode=?",
                (calculation_id, *self.store.scope),
            ) as cursor:
                row = await cursor.fetchone()
        return RetailSummary.model_validate_json(row[0]) if row else None


def demo_dataset(
    week: date, owner: str, database: str, *, as_of: date
) -> RetailDataset:
    """Создать ограниченную синтетику со скидками, сертификатом и возвратом.

    Нормализованные поля вымышлены, не являются ответом REST и не подтверждают
    объекты УНФ. Неподдержанная история возвращается unavailable.
    """
    period = iso_week_period(week, as_of=as_of)
    available = week in {
        date(2026, 11, 23),
        date(2026, 11, 30),
        date(2025, 11, 24),
        date(2025, 12, 1),
    }
    lines = []
    if available:
        for idx, (doc, store, operation, category, amount, units) in enumerate(
            [
                ("sale-a", "store-a", "sale", "goods", "1000.10", "2"),
                ("sale-a", "store-a", "sale", "coffee", "200", "1"),
                ("sale-b", "store-b", "sale", "goods", "500", "1"),
                ("return-c", "store-a", "return", "goods", "100", "1"),
                ("certificate", "store-a", "sale", "gift_certificate", "3000", "1"),
            ]
        ):
            lines.append(
                RetailLine(
                    line_id=f"line-{idx}",
                    document_id=doc,
                    original_document_id="prior-sale"
                    if operation == "return"
                    else None,
                    store_id=store,
                    organization_id="org-demo",
                    product_id=f"sku-{idx}",
                    occurred_at=f"{week}T12:00:00+03:00",
                    operation=operation,
                    category=category,
                    amount_after_discount=amount,
                    quantity=units,
                )
            )
    return RetailDataset(
        dataset_id=str(uuid4()),
        owner_id=owner,
        database_id=database,
        retrieved_at=datetime.now(MOSCOW),
        period=period,
        status="complete" if available else "unavailable",
        lines=tuple(lines),
        active_store_ids=("store-a", "store-b") if available else None,
        warnings=() if available else ("demo_period_unavailable",),
    )
