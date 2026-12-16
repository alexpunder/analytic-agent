"""Чтение выбранных сохранённых WB/1С снимков без API и модели."""

from datetime import date

from src.analytics.company import CompanySummary, RevenueBlock, compose_company
from src.integrations.onec.channels import ChannelService
from src.integrations.onec.retail import RetailService
from src.integrations.wildberries.config import WBSettings
from src.reports.onec import RetailReportService
from src.reports.store import WBReportStore


class CompanyService:
    def __init__(self, retail: RetailService, wb_settings: WBSettings):
        self.retail = retail
        self.wb_settings = wb_settings

    async def from_saved(
        self,
        retail_report_id: str,
        channel_ids: dict[str, str],
        wb_report_id: str | None = None,
        event_coverage: dict[str, tuple[str, ...]] | None = None,
    ):
        """Сохранить ограниченную сводку из своих существующих mock-снимков.

        Args:
            retail_report_id: ID готового отчёта розницы своей базы/владельца.
            channel_ids: online/wholesale/golden_apple → snapshot_id; производство
                не выручка. Повторный источник/чужой ID отвергается.
            wb_report_id: Свой WBReport в кабинете WBSettings либо None.
            event_coverage: Явная каноническая таблица событий только для demo.
                None оставляет выбранную сумму недоступной; локальные ID разных
                API нельзя считать доказательством отсутствия двойного счёта.
        Returns:
            CompanySummary с источниками, пропусками и доступной выбранной суммой.
            Полный итог/прибыль null. Нет запросов источников/LLM и FX-конвертации.
        Raises:
            ValueError: Live-режим, чужой источник, неподдержанный канал/период.
        """
        retail = self.retail
        if retail.settings.mode != "mock" or self.wb_settings.mode != "mock":
            raise ValueError("Общая сводка пока поддерживает только синтетику")
        report = await RetailReportService(retail).get(retail_report_id)
        if report is None:
            raise ValueError("Отчёт розницы недоступен")
        current = report.summary.current
        coverage = event_coverage or {}

        def block(channel, source, value, status, period):
            return RevenueBlock(
                channel=channel,
                source_id=source,
                period=period,
                currency="RUB",
                definition_id="demo_net_revenue_after_seller_discount",
                status=status,
                revenue=value,
                economic_event_ids=coverage.get(channel),
            )

        blocks = [
            block(
                "retail",
                current.source_id,
                current.metrics["revenue"].value,
                current.status,
                current.period,
            )
        ]
        channels = ChannelService(retail.settings, retail.store.scope[0])
        for channel, snapshot_id in channel_ids.items():
            if channel not in {"online", "wholesale", "golden_apple"}:
                raise ValueError("Неподдержанный денежный канал")
            result = await channels.get(snapshot_id)
            if result is None or result.channel != channel:
                raise ValueError("Канал недоступен")
            blocks.append(
                block(
                    channel,
                    result.source_id,
                    result.metrics["revenue"],
                    result.status,
                    result.period,
                )
            )
        if wb_report_id:
            wb = await WBReportStore(
                self.wb_settings.database_path,
                retail.store.scope[0],
                self.wb_settings.account_id,
                "mock",
            ).get(wb_report_id)
            if wb is None:
                raise ValueError("Отчёт WB недоступен")
            metric = next(
                (
                    m
                    for m in wb.summary.metrics
                    if m.id == "revenue_before_spp" and m.currency == "RUB"
                ),
                None,
            )
            if metric is None:
                raise ValueError("Нет совместимой RUB-метрики WB")
            blocks.append(
                block(
                    "wb",
                    wb.report_id,
                    metric.current.value,
                    "complete" if metric.current.status == "available" else "partial",
                    wb.summary.period,
                )
            )
        summary = compose_company(blocks, current.period)
        async with retail.store.connect() as db:
            await db.execute("""CREATE TABLE IF NOT EXISTS onec_company_reports (
                id TEXT PRIMARY KEY, owner_id TEXT, database_id TEXT, mode TEXT, body TEXT)""")
            await db.execute(
                "INSERT INTO onec_company_reports VALUES (?, ?, ?, ?, ?)",
                (summary.summary_id, *retail.store.scope, summary.model_dump_json()),
            )
            await db.commit()
        return summary

    async def get(self, summary_id: str) -> CompanySummary | None:
        """Прочитать свой готовый снимок без модели, источников и пересчёта; чужой → None."""
        async with self.retail.store.connect() as db:
            async with db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='onec_company_reports' AND type='table'"
            ) as cursor:
                if await cursor.fetchone() is None:
                    return None
            async with db.execute(
                "SELECT body FROM onec_company_reports WHERE id=? AND owner_id=? AND database_id=? AND mode=?",
                (summary_id, *self.retail.store.scope),
            ) as cursor:
                row = await cursor.fetchone()
        return CompanySummary.model_validate_json(row[0]) if row else None
