"""Локальные снимки пилотной розницы, полученной из рабочей УНФ."""

import sqlite3
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, localcontext
from hashlib import sha256
from typing import Literal
from uuid import UUID, uuid4

from aiosqlite import Connection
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


class ODataRetailChange(Contract):
    previous: Decimal
    absolute: Decimal
    percent: Decimal | None


class ODataRetailPrevious(Contract):
    """Сохранённое сравнение с конкретной предыдущей версией."""

    report_id: str
    week_start: date
    net_revenue: ODataRetailChange
    sale_checks: ODataRetailChange
    average_check: ODataRetailChange | None
    items_per_check: ODataRetailChange | None


class ODataWeekReport(Contract):
    """Готовые агрегаты и время чтения без исходных документов."""

    report_id: str
    created_at: AwareDatetime
    methodology_version: Literal["onec-odata-retail-pilot-v1"] = (
        "onec-odata-retail-pilot-v1"
    )
    audit: ODataWeekAudit
    drivers: ODataRetailDrivers | None = None
    previous: ODataRetailPrevious | None = None


def _week_change(current: Decimal, previous: Decimal) -> ODataRetailChange:
    with localcontext() as context:
        context.prec = 40
        delta = current - previous
        return ODataRetailChange(
            previous=previous,
            absolute=delta,
            percent=rounded(delta / abs(previous) * 100) if previous else None,
        )


def compare_retail_weeks(
    current: ODataWeekReport, previous: ODataWeekReport
) -> ODataRetailPrevious | None:
    """Сравнить соседние сопоставимые снимки одной рабочей публикации и учётной записи."""
    later, earlier = current.audit, previous.audit
    if (
        later.week_start - earlier.week_start != timedelta(days=7)
        or earlier.week_end_exclusive != later.week_start
        or not later.currency
        or later.currency != earlier.currency
        or current.methodology_version != previous.methodology_version
        or later.candidate is None
        or earlier.candidate is None
    ):
        return None
    fields = {}
    for metric in ("average_check", "items_per_check"):
        now = getattr(current.drivers, metric) if current.drivers else None
        before = getattr(previous.drivers, metric) if previous.drivers else None
        fields[metric] = (
            _week_change(now, before)
            if now is not None and before is not None
            else None
        )
    return ODataRetailPrevious(
        report_id=previous.report_id,
        week_start=earlier.week_start,
        net_revenue=_week_change(
            later.candidate.net_revenue, earlier.candidate.net_revenue
        ),
        sale_checks=_week_change(
            Decimal(later.candidate.sale_documents_with_included_lines),
            Decimal(earlier.candidate.sale_documents_with_included_lines),
        ),
        **fields,
    )


class ODataWeekResult(Contract):
    """Результат сбора или безопасный код ошибки без деталей подключения."""

    report: ODataWeekReport | None = None
    issue: str | None = None


def odata_report_scope_key(settings: ODataSettings) -> str:
    """Локальный ключ публикации и учётной записи, без пароля."""
    identity = (settings.endpoint(), settings.username.get_secret_value())
    return sha256(repr(identity).encode()).hexdigest()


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

    async def _origins_table(self, connection) -> None:
        await connection.execute("""CREATE TABLE IF NOT EXISTS onec_odata_week_origins (
            owner_id TEXT NOT NULL, report_id TEXT NOT NULL, scope_key TEXT NOT NULL,
            week_start TEXT NOT NULL, PRIMARY KEY (owner_id, report_id),
            FOREIGN KEY (owner_id, report_id) REFERENCES onec_odata_week_reports(owner_id, id)
            ON DELETE CASCADE)""")
        await connection.execute("""CREATE INDEX IF NOT EXISTS onec_odata_week_scope
            ON onec_odata_week_origins(owner_id, scope_key, week_start)""")

    async def _previous_report(self, connection, scope_key: str, week_start: date):
        if week_start.toordinal() <= 7:
            return None
        async with connection.execute(
            """SELECT reports.body FROM onec_odata_week_origins AS origin
               JOIN onec_odata_week_reports AS reports
                 ON reports.owner_id=origin.owner_id AND reports.id=origin.report_id
               WHERE origin.owner_id=? AND origin.scope_key=? AND origin.week_start=?
               ORDER BY reports.created_at DESC, reports.id DESC LIMIT 1""",
            (self.owner_id, scope_key, (week_start - timedelta(days=7)).isoformat()),
        ) as cursor:
            row = await cursor.fetchone()
        return ODataWeekReport.model_validate_json(row["body"]) if row else None

    async def collect(
        self,
        settings: ODataSettings,
        week_start: date,
        *,
        report_id: UUID | None = None,
        save_guard: Callable[[Connection], Awaitable[bool]] | None = None,
    ) -> ODataWeekResult:
        """Прочитать одобренную неделю и атомарно сохранить агрегаты в SQLite."""
        if not settings.permits_report(week_start, week_start + timedelta(days=6)):
            return ODataWeekResult(issue="week_not_enabled")
        try:
            scope_key = odata_report_scope_key(settings)
            snapshot = await read_odata_week_snapshot(settings, week_start)
        except ODataIssue as exc:
            return ODataWeekResult(issue=exc.code)
        report = ODataWeekReport(
            report_id=str(report_id or uuid4()),
            created_at=datetime.now(UTC),
            audit=snapshot.audit,
            drivers=retail_drivers(snapshot.audit.candidate)
            if snapshot.audit.candidate
            else None,
        )
        try:
            async with self.database.connect() as connection:
                if save_guard is not None:
                    await connection.execute("BEGIN IMMEDIATE")
                    if not await save_guard(connection):
                        await connection.rollback()
                        return ODataWeekResult(issue="release_superseded")
                await self._table(connection)
                await self._origins_table(connection)
                previous = await self._previous_report(
                    connection, scope_key, week_start
                )
                if previous is not None:
                    report = report.model_copy(
                        update={"previous": compare_retail_weeks(report, previous)}
                    )
                await connection.execute(
                    "INSERT INTO onec_odata_week_reports VALUES (?, ?, ?, ?)",
                    (
                        self.owner_id,
                        report.report_id,
                        report.created_at.isoformat(),
                        report.model_dump_json(),
                    ),
                )
                await connection.execute(
                    "INSERT INTO onec_odata_week_origins VALUES (?, ?, ?, ?)",
                    (
                        self.owner_id,
                        report.report_id,
                        scope_key,
                        week_start.isoformat(),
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

    async def latest_ready_id(self, scope_key: str, week_start: date) -> UUID | None:
        """Найти последний сверенный снимок этой публикации не позже нужной недели."""
        async with self.database.connect() as connection:
            await self._table(connection)
            await self._origins_table(connection)
            async with connection.execute(
                """SELECT reports.id FROM onec_odata_week_origins AS origin
                   JOIN onec_odata_week_reports AS reports
                     ON reports.owner_id=origin.owner_id AND reports.id=origin.report_id
                   WHERE origin.owner_id=? AND origin.scope_key=? AND origin.week_start<=?
                     AND json_type(reports.body, '$.audit.candidate')='object'
                   ORDER BY origin.week_start DESC, reports.created_at DESC, reports.id DESC
                   LIMIT 1""",
                (self.owner_id, scope_key, week_start.isoformat()),
            ) as cursor:
                row = await cursor.fetchone()
        return UUID(row["id"]) if row else None

    async def ready_for_week(
        self, scope_key: str, week_start: date
    ) -> ODataWeekReport | None:
        """Прочитать последний сверенный снимок точной недели в заданном OData scope."""
        async with self.database.connect() as connection:
            await self._table(connection)
            await self._origins_table(connection)
            async with connection.execute(
                """SELECT reports.body FROM onec_odata_week_origins AS origin
                   JOIN onec_odata_week_reports AS reports
                     ON reports.owner_id=origin.owner_id AND reports.id=origin.report_id
                   WHERE origin.owner_id=? AND origin.scope_key=? AND origin.week_start=?
                     AND json_type(reports.body, '$.audit.candidate')='object'
                   ORDER BY reports.created_at DESC, reports.id DESC LIMIT 1""",
                (self.owner_id, scope_key, week_start.isoformat()),
            ) as cursor:
                row = await cursor.fetchone()
        return ODataWeekReport.model_validate_json(row["body"]) if row else None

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
    comparison = report.previous
    change_count = 0
    if comparison:
        lines.append(f"**К неделе с {comparison.week_start:%d.%m.%Y}**")
        for label, change, unit in (
            ("Нетто-выручка", comparison.net_revenue, "₽"),
            ("Чеки продажи", comparison.sale_checks, "чеков"),
        ):
            percent = f" ({change.percent:+.2f}%)" if change.percent is not None else ""
            lines.append(f"- {label}: {change.absolute:+f} {unit}{percent}.")
            change_count += 1
    lines.append(f"Методика: `{report.methodology_version}`.")
    return "\n\n".join(lines), len(facts) + change_count
