"""Локальные снимки пилотной розницы, полученной из рабочей УНФ."""

import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, localcontext
from typing import Literal
from uuid import uuid4

from pydantic import AwareDatetime, TypeAdapter

from src.integrations.onec.odata import ODataIssue, ODataSettings
from src.integrations.onec.odata_week import (
    ODataStoreEvidence,
    ODataWeekAudit,
    WeekRetailCandidate,
    read_odata_week_snapshot,
)
from src.reports.owners.base import Contract
from src.reports.owners.calculations import rounded
from src.storage.sqlite import SQLiteDatabase


class ODataRetailDrivers(Contract):
    """Готовые показатели чека по рабочей неделе."""

    average_check: Decimal | None
    items_per_check: Decimal | None


class ODataReportStore(ODataStoreEvidence):
    """Локальный разрез рабочей розницы с готовыми показателями чека."""

    drivers: ODataRetailDrivers | None = None


STORE_EVIDENCE = TypeAdapter(tuple[ODataReportStore, ...])


def retail_drivers(candidate: WeekRetailCandidate) -> ODataRetailDrivers:
    """Рассчитать средний чек и количество запасов и услуг на чек продажи."""
    checks = candidate.sale_documents_with_included_lines
    if not checks:
        return ODataRetailDrivers(average_check=None, items_per_check=None)
    with localcontext() as context:
        context.prec = 40
        return ODataRetailDrivers(
            average_check=rounded(candidate.net_revenue / checks),
            items_per_check=rounded(candidate.net_quantity_including_services / checks),
        )


class ODataWeekReport(Contract):
    """Готовые агрегаты и время чтения без исходных документов."""

    report_id: str
    created_at: AwareDatetime
    methodology_version: Literal["onec-odata-retail-pilot-v1"] = (
        "onec-odata-retail-pilot-v1"
    )
    audit: ODataWeekAudit
    drivers: ODataRetailDrivers | None = None


class ODataWeekResult(Contract):
    """Результат сбора или безопасный код ошибки без деталей подключения."""

    report: ODataWeekReport | None = None
    issue: str | None = None


class ODataWeekReports:
    def __init__(self, database: SQLiteDatabase, owner_id: str):
        self.database, self.owner_id = database, owner_id

    async def _table(self, connection) -> None:
        await connection.execute("""CREATE TABLE IF NOT EXISTS onec_odata_week_reports (
            owner_id TEXT NOT NULL, id TEXT NOT NULL, created_at TEXT NOT NULL,
            body TEXT NOT NULL, PRIMARY KEY (owner_id, id))""")

    async def _evidence_table(self, connection) -> None:
        await connection.execute("""CREATE TABLE IF NOT EXISTS onec_odata_store_evidence (
            owner_id TEXT NOT NULL, report_id TEXT NOT NULL, body TEXT NOT NULL,
            PRIMARY KEY (owner_id, report_id),
            FOREIGN KEY (owner_id, report_id) REFERENCES onec_odata_week_reports(owner_id, id)
            ON DELETE CASCADE)""")

    async def collect(
        self, settings: ODataSettings, week_start: date
    ) -> ODataWeekResult:
        """Прочитать одобренную неделю и атомарно сохранить агрегаты в SQLite."""
        if not settings.enabled or week_start != settings.pilot_week_start:
            return ODataWeekResult(issue="week_not_enabled")
        try:
            snapshot = await read_odata_week_snapshot(settings, week_start)
        except ODataIssue as exc:
            return ODataWeekResult(issue=exc.code)
        report = ODataWeekReport(
            report_id=str(uuid4()),
            created_at=datetime.now(UTC),
            audit=snapshot.audit,
            drivers=retail_drivers(snapshot.audit.candidate)
            if snapshot.audit.candidate
            else None,
        )
        try:
            async with self.database.connect() as connection:
                await self._table(connection)
                await connection.execute(
                    "INSERT INTO onec_odata_week_reports VALUES (?, ?, ?, ?)",
                    (
                        self.owner_id,
                        report.report_id,
                        report.created_at.isoformat(),
                        report.model_dump_json(),
                    ),
                )
                if snapshot.stores is not None:
                    stores = tuple(
                        ODataReportStore(
                            store_id=row.store_id,
                            candidate=row.candidate,
                            label=row.label,
                            drivers=retail_drivers(row.candidate),
                        )
                        for row in snapshot.stores
                    )
                    await self._evidence_table(connection)
                    await connection.execute(
                        "INSERT INTO onec_odata_store_evidence VALUES (?, ?, ?)",
                        (
                            self.owner_id,
                            report.report_id,
                            STORE_EVIDENCE.dump_json(stores).decode(),
                        ),
                    )
                await connection.commit()
        except (OSError, sqlite3.Error, RuntimeError):
            return ODataWeekResult(issue="local_storage")
        return ODataWeekResult(report=report)

    async def get(self, report_id: str) -> ODataWeekReport | None:
        """Открыть свой снимок по ID через локальное хранилище."""
        async with self.database.connect() as connection:
            await self._table(connection)
            async with connection.execute(
                "SELECT body FROM onec_odata_week_reports WHERE owner_id=? AND id=?",
                (self.owner_id, report_id),
            ) as cursor:
                row = await cursor.fetchone()
        return ODataWeekReport.model_validate_json(row["body"]) if row else None

    async def recent(self) -> tuple[ODataWeekReport, ...]:
        """Показать до 30 последних снимков текущего владельца."""
        async with self.database.connect() as connection:
            await self._table(connection)
            async with connection.execute(
                "SELECT body FROM onec_odata_week_reports WHERE owner_id=? "
                "ORDER BY created_at DESC, id DESC LIMIT 30",
                (self.owner_id,),
            ) as cursor:
                rows = await cursor.fetchall()
        return tuple(ODataWeekReport.model_validate_json(row["body"]) for row in rows)

    async def get_store_evidence(
        self, report_id: str
    ) -> tuple[ODataReportStore, ...] | None:
        """Прочитать детализацию владельца для офлайн-сверки по ID магазинов."""
        async with self.database.connect() as connection:
            await self._table(connection)
            await self._evidence_table(connection)
            async with connection.execute(
                "SELECT body FROM onec_odata_store_evidence WHERE owner_id=? AND report_id=?",
                (self.owner_id, report_id),
            ) as cursor:
                row = await cursor.fetchone()
        return STORE_EVIDENCE.validate_json(row["body"]) if row else None


ODATA_WEEK_ISSUES = {
    "week_not_enabled": "Проверьте разрешённую закрытую неделю в настройках OData.",
    "local_storage": "Локальный снимок сохранить не удалось.",
    "currency_not_confirmed": "Рублёвая валюта не подтверждена.",
    "item_type_not_confirmed": "Справочник не подтвердил типы всех строк.",
    "retail_store_not_confirmed": "Справочник не подтвердил все розничные точки.",
    "stock_lines_not_reconciled": "Строки не прошли сверку с заголовками.",
}


def render_odata_week(result: ODataWeekResult) -> tuple[str, int]:
    """Показать сохранённые значения и ограничения без интерпретации модели."""
    report = result.report
    if report is None:
        return ODATA_WEEK_ISSUES.get(
            result.issue, "Недельный сбор из 1С не завершён."
        ), 0
    audit = report.audit
    end = audit.week_end_exclusive - timedelta(days=1)
    lines = [
        f"**Розница 1С через OData · {audit.week_start:%d.%m.%Y} — {end:%d.%m.%Y}**",
        "Рабочая УНФ. Пилотный расчёт по видимым документам. Бизнес-приёмка ожидается.",
    ]
    candidate = audit.candidate
    if candidate is None:
        lines.append("Показатели розницы недоступны.")
        lines.extend(
            ODATA_WEEK_ISSUES[i]
            for i in audit.candidate_issues
            if i in ODATA_WEEK_ISSUES
        )
        return "\n\n".join(lines), 0
    facts = (
        f"Нетто-выручка: **{candidate.net_revenue:.2f} ₽**",
        f"Чеки продажи после исключений: **{candidate.sale_documents_with_included_lines}**",
        f"Возвраты после исключений: **{candidate.returns_after_exclusions:.2f} ₽**",
        f"Нетто-количество товаров: **{candidate.net_stock_quantity:f}**",
        f"Нетто-количество товаров и услуг: **{candidate.net_quantity_including_services:f}**",
    )
    lines.append("\n".join(f"- {fact}" for fact in facts))
    lines.append(f"Методика: `{report.methodology_version}`.")
    return "\n\n".join(lines), len(facts)
