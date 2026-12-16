"""Сохраняемый отчёт demo-розницы: собственный контракт, без подмены WB-схемы."""

from datetime import date, datetime
from typing import Literal
from uuid import uuid4

from pydantic import AwareDatetime

from src.analytics.onec_contracts import Contract
from src.analytics.onec_grounding import POLICY, render_retail
from src.analytics.onec_retail import RetailSummary
from src.analytics.wb_weekly import MOSCOW
from src.integrations.onec.retail import RetailService
from src.reports.wb import ChartPoint, ReportChart
from src.tools.onec import retail_view


class RetailReport(Contract):
    schema_version: Literal[1] = 1
    report_id: str
    revision: int
    parent_id: str | None
    created_at: AwareDatetime
    include_yoy: bool
    presentation_version: Literal["onec-grounded-v1"] = POLICY
    summary: RetailSummary
    markdown: str
    charts: tuple[ReportChart, ...]


def retail_charts(summary: RetailSummary) -> tuple[ReportChart, ...]:
    """Построить отдельные шкалы KPI только из полных точек; null не равен нулю."""
    charts = []
    for key in ("revenue", "sale_checks", "units", "average_check", "items_per_check"):
        points = []
        for label, week in (
            ("Текущая неделя", summary.current),
            ("Предыдущая неделя", summary.previous),
            ("Прошлый год", summary.year_ago),
        ):
            if (
                week
                and week.status == "complete"
                and week.metrics[key].value is not None
            ):
                value = week.metrics[key].value
                points.append(
                    ChartPoint(
                        label=week.metrics[key].title,
                        period=label,
                        value=value,
                        exact=str(value),
                    )
                )
        if points:
            charts.append(
                ReportChart(
                    title=summary.current.metrics[key].title,
                    unit="money" if key in {"revenue", "average_check"} else "units",
                    currency=summary.current.metrics[key].unit,
                    points=points,
                )
            )
    return tuple(charts)


def retail_breakdown_charts(summary: RetailSummary) -> tuple[ReportChart, ...]:
    """Проецировать готовые полные агрегаты на топ-10 магазинов/товаров, без расчёта денег."""
    week = summary.current
    if week.status != "complete":
        return ()
    stores = {
        key: values["revenue"].value
        for key, values in week.stores.items()
        if values.get("revenue") and values["revenue"].value is not None
    }
    charts = []
    for title, values in (
        ("Магазины: нетто-выручка", stores),
        ("Товары goods: нетто-выручка", week.products),
    ):
        points = [
            ChartPoint(
                label=key, period="Текущая неделя", value=value, exact=str(value)
            )
            for key, value in sorted(values.items(), key=lambda p: (-p[1], p[0]))[:10]
        ]
        if points:
            charts.append(
                ReportChart(
                    title=title + (" · первые 10" if len(values) > 10 else ""),
                    unit="money",
                    currency="RUB",
                    points=points,
                )
            )
    return tuple(charts)


class RetailReportService:
    def __init__(self, retail: RetailService):
        self.retail, self.store = retail, retail.store

    async def _table(self, db):
        await db.execute("""CREATE TABLE IF NOT EXISTS onec_retail_reports (
            id TEXT PRIMARY KEY, owner_id TEXT, database_id TEXT, mode TEXT,
            week TEXT, revision INTEGER, parent_id TEXT, status TEXT, body TEXT,
            UNIQUE(owner_id,database_id,mode,week,revision))""")

    async def create(
        self, week: date, *, include_yoy: bool = False, parent_id: str | None = None
    ) -> RetailReport:
        """Создать новую версию отчёта, синтетические источники и готовые графики.

        Args:
            week: Закрытая ISO-неделя в Москве; демо 2026-11-30.
            include_yoy: Добавить ту же ISO-неделю прошлого года.
            parent_id: Свой готовый отчёт этой недели для обновления; None — новый.
        Returns:
            Снимок с источниками/версией/текстом; ready не доказывает полноту.
            Открытие через get не вызывает модель, API или расчёт. Новый сбор
            возможен только при ONEC_ENABLED=true и mode=mock.
        Raises:
            ValueError: Неверный родитель/неделя либо сбор выключен/live.
        """
        if parent_id:
            parent = await self.get(parent_id)
            if (
                parent is None
                or parent.summary.current.period.start != week
                or parent.include_yoy != include_yoy
            ):
                raise ValueError("Родитель не соответствует отчёту")
        report_id = str(uuid4())
        async with self.store.connect() as db:
            await self._table(db)
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "SELECT COALESCE(MAX(revision),0)+1 FROM onec_retail_reports WHERE owner_id=? AND database_id=? AND mode=? AND week=?",
                (*self.store.scope, str(week)),
            ) as cursor:
                revision = (await cursor.fetchone())[0]
            await db.execute(
                "INSERT INTO onec_retail_reports VALUES (?, ?, ?, ?, ?, ?, ?, 'running', NULL)",
                (report_id, *self.store.scope, str(week), revision, parent_id),
            )
            await db.commit()
        try:
            summary = await self.retail.collect(week, include_yoy=include_yoy)
            report = RetailReport(
                report_id=report_id,
                revision=revision,
                parent_id=parent_id,
                created_at=datetime.now(MOSCOW),
                include_yoy=include_yoy,
                summary=summary,
                markdown=render_retail(retail_view(summary, details=True, limit=10)),
                charts=retail_charts(summary),
            )
        except Exception:
            async with self.store.connect() as db:
                await db.execute(
                    "UPDATE onec_retail_reports SET status='failed' WHERE id=? AND owner_id=? AND database_id=? AND mode=? AND status='running'",
                    (report_id, *self.store.scope),
                )
                await db.commit()
            raise
        async with self.store.connect() as db:
            await db.execute(
                "UPDATE onec_retail_reports SET status='ready', body=? WHERE id=? AND owner_id=? AND database_id=? AND mode=? AND status='running'",
                (report.model_dump_json(), report_id, *self.store.scope),
            )
            await db.commit()
        return report

    async def get(self, report_id: str) -> RetailReport | None:
        """Открыть свой готовый снимок без модели, интеграции и пересчёта; чужой → None."""
        async with self.store.connect() as db:
            await self._table(db)
            async with db.execute(
                "SELECT body FROM onec_retail_reports WHERE id=? AND owner_id=? AND database_id=? AND mode=? AND status='ready'",
                (report_id, *self.store.scope),
            ) as cursor:
                row = await cursor.fetchone()
        return RetailReport.model_validate_json(row[0]) if row else None

    async def recent(self) -> list[dict]:
        """Последние 50 своих версий; running после сбоя считается незавершённым."""
        async with self.store.connect() as db:
            await self._table(db)
            async with db.execute(
                "SELECT id,week,revision,status FROM onec_retail_reports WHERE owner_id=? AND database_id=? AND mode=? ORDER BY rowid DESC LIMIT 50",
                self.store.scope,
            ) as cursor:
                return [
                    dict(zip(("id", "week", "revision", "status"), row, strict=True))
                    for row in await cursor.fetchall()
                ]
