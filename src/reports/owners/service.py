"""Единый прикладной сценарий сохранения и чтения полного mock-отчёта."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from src.integrations.onec.channels import ChannelService
from src.integrations.onec.retail import RetailService
from src.integrations.wildberries.summary import WBWeeklySummaryService
from src.reports.owners.blueprint import build_periods
from src.reports.owners.constants import METHODOLOGY_VERSION, TIMEZONE, DemoScenario
from src.reports.owners.inputs import DemoInputs, ManualInput
from src.reports.owners.manual import attach_manual_inputs
from src.reports.owners.mock import bind_demo_sources, load_demo_inputs, load_fixture
from src.reports.owners.models import OwnerReport, OwnerReportRequest, ReportContext
from src.reports.owners.policies import load_demo_policy
from src.reports.owners.scenarios import OwnerReportInvocation
from src.reports.owners.sections import build_owner_report
from src.reports.owners.store import OwnerReportRun, OwnerReportStore

_BUILDER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="owner-report")


class OwnerReportService:
    """Запускает один mock-пайплайн; scope задаётся сервисами WB и 1С."""

    def __init__(
        self,
        path: Path,
        *,
        wb: WBWeeklySummaryService,
        retail: RetailService,
        channels: ChannelService,
        marketplace_profile: Literal[
            "normalized_stub", "native_analytics_mock"
        ] = "normalized_stub",
        timeout_seconds: int = 120,
        max_source_rows: int = 10000,
    ):
        self._owner, database, mode = retail.store.scope
        if (
            channels.store.scope != retail.store.scope
            or wb.source.store.owner_id != self._owner
            or wb.source.settings.mode != mode
        ):
            raise ValueError("Владельцы, базы или режимы сервисов расходятся")
        self.store = OwnerReportStore(
            path,
            owner_id=self._owner,
            wb_account=wb.source.store.account_id,
            onec_database=database,
            mode=mode,
        )
        self._mode = mode
        self._wb, self._retail, self._channels = wb, retail, channels
        self._profile = marketplace_profile
        self._timeout_seconds, self._max_source_rows = timeout_seconds, max_source_rows

    def _context(self, request: OwnerReportRequest) -> ReportContext:
        request = OwnerReportRequest.model_validate(request.model_dump())
        periods = build_periods(request, as_of=datetime.now(ZoneInfo(TIMEZONE)).date())
        if periods.current.start != load_fixture().anchor:
            raise ValueError("Полный demo-набор поддерживает только неделю 2026-11-30")
        if (
            self._profile == "native_analytics_mock"
            and request.demo_scenario != DemoScenario.FULL
        ):
            raise ValueError("Native-профиль поддерживает только full_demo")
        context = ReportContext(
            owner_id=self._owner,
            request=request,
            periods=periods,
            mode=self._mode,
            policy=load_demo_policy(),
            methodology_version=METHODOLOGY_VERSION,
            timeout_seconds=self._timeout_seconds,
            max_source_rows=self._max_source_rows,
        )
        return bind_demo_sources(
            context,
            wb=self._wb,
            retail=self._retail,
            channels=self._channels,
            marketplace_profile=self._profile,
        )

    async def create(self, request: OwnerReportRequest) -> OwnerReportRun:
        """Собрать первую ревизию для запроса и его runtime-контекста.

        Повтор той же операции возвращает готовую или выполняющуюся версию.
        Неудачную попытку можно повторить с её сохранённым bundle. Если записи
        входов ещё не было, полный сбор начинается заново. Ошибка валидации
        запроса или занятая другим отчётом база поднимается до начала сборки.
        """
        return await self._execute(self._context(request), parent=None)

    async def primary_run(self, request: OwnerReportRequest) -> OwnerReportRun | None:
        """Прочитать состояние первоначальной ревизии для того же запроса и профиля."""
        return await self.store.primary_run(self._context(request))

    async def start(
        self, invocation: OwnerReportInvocation, *, wait_seconds: float = 0
    ) -> OwnerReportRun:
        """Принять запрос и запустить сборку вне цикла чата или MCP-сессии.

        Возвращает ID и текущее состояние. wait_seconds ограничивает ожидание
        результата вызывающим кодом; отмена ожидания не отменяет сборку.
        """
        invocation = OwnerReportInvocation.model_validate(invocation.model_dump())
        context = self._context(invocation.parameters)
        claim = await self.store.claim(context, parent=None, invocation=invocation)
        if not claim.acquired:
            return claim.run

        def execute():
            return asyncio.run(self._build(context, claim.run))

        future = _BUILDER.submit(execute)
        if wait_seconds > 0:
            done, _ = await asyncio.wait(
                {asyncio.wrap_future(future)}, timeout=wait_seconds
            )
            if done:
                return future.result()
        return claim.run

    async def refresh(self, report_id: str) -> OwnerReportRun:
        """Собрать следующую ревизию из новых входов для готового своего снимка.

        Один родитель даёт одного преемника, включая повторы команды. Следующее
        обновление принимает ID преемника. Новый профиль/версия требуют create.
        """
        parent = await self.get(report_id)
        if parent is None:
            raise ValueError("Готовый отчёт недоступен")
        context = self._context(parent.context.request)
        if context != parent.context:
            raise ValueError("Контекст изменился; для новых параметров нужен create")
        return await self._execute(context, parent=parent)

    async def import_manual(
        self, report_id: str, manual: ManualInput
    ) -> OwnerReportRun:
        """Сохранить ревизию из исходного mock-снимка и синтетического справочника.

        Повтор с тем же родителем и содержимым возвращает прежнюю ревизию.
        Отчёт и входы читаются в текущем scope. Источники и модель не вызываются.
        """
        parent = await self.get(report_id)
        if parent is None:
            raise ValueError("Исходный снимок недоступен")
        base = await self.store.get_inputs(report_id)
        if base is None or base.context != parent.context:
            raise ValueError("Входы исходного снимка недоступны")
        manual = ManualInput.model_validate(manual.model_dump(mode="python"))
        inputs = attach_manual_inputs(base, manual, now=datetime.now(UTC))
        return await self._execute(inputs.context, parent=parent, supplied=inputs)

    async def get(self, report_id: str) -> OwnerReport | None:
        """Вернуть готовый снимок по ID в текущем scope либо None; только SQLite."""
        return await self.store.get(report_id)

    async def status(self, report_id: str) -> OwnerReportRun | None:
        """Вернуть состояние запуска, контрольные времена и безопасный код сбоя."""
        return await self.store.status(report_id)

    async def _execute(
        self,
        context: ReportContext,
        *,
        parent: OwnerReport | None,
        supplied: DemoInputs | None = None,
    ) -> OwnerReportRun:
        claim = await self.store.claim(context, parent=parent)
        run = claim.run
        if not claim.acquired:
            return run
        return await self._build(context, run, supplied=supplied)

    async def _build(
        self,
        context: ReportContext,
        run: OwnerReportRun,
        *,
        supplied: DemoInputs | None = None,
    ) -> OwnerReportRun:
        failure = "inputs_failed"
        try:
            budget = (run.deadline - datetime.now(UTC)).total_seconds()
            async with asyncio.timeout(budget):
                if run.inputs_at is None:
                    inputs = (
                        supplied
                        if supplied is not None
                        else await load_demo_inputs(
                            context,
                            wb=self._wb,
                            retail=self._retail,
                            channels=self._channels,
                            now=run.started_at,
                            marketplace_profile=self._profile,
                        )
                    )
                    if inputs.context != context:
                        raise ValueError("Входы другого запуска")
                    await self.store.save_inputs(run, inputs)
                else:
                    inputs = await self.store.get_inputs(run.id)
                    if inputs is None or inputs.context != context:
                        raise ValueError(
                            "Сохранённые входы отсутствуют или несовместимы"
                        )

                failure = "assembly_failed"
                report = await asyncio.to_thread(
                    build_owner_report,
                    inputs,
                    created_at=run.created_at,
                    report_id=run.id,
                )
                report = report.model_copy(
                    update={"revision": run.revision, "parent_id": run.parent_id}
                )
                failure = "save_failed"
                await self.store.finish(run, report)
        except asyncio.CancelledError:
            await self.store.fail(run, "cancelled")
            raise
        except TimeoutError:
            await self.store.fail(run, "timeout")
        except Exception:
            await self.store.fail(run, failure)
        result = await self.status(run.id)
        if result is None:
            raise RuntimeError("Состояние запуска недоступно")
        return result
