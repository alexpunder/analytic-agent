"""Загрузка WB по запросу, сохранение страниц и агрегатов без вызова LLM."""

import asyncio
import json
import threading
from datetime import UTC, datetime
from uuid import uuid4

from src.analytics.contracts import AnalysisPeriod
from src.analytics.wb import WBAggregator
from src.integrations.wildberries.client import WBClient, WBError
from src.integrations.wildberries.config import WBSettings
from src.integrations.wildberries.contracts import ASSETS
from src.integrations.wildberries.models import WBDataset, WBRequest
from src.integrations.wildberries.store import WBStore

_LOAD_LOCK = threading.Lock()
MAX_ROWS = 100000


class WBService:
    def __init__(self, settings: WBSettings, owner_id: str = "local"):
        self.settings = settings
        self.store = WBStore(settings.database_path, owner_id, settings.account_id)
        self.next_request: dict[str, float] = {}

    async def load(self, query: WBRequest) -> WBDataset:
        if not _LOAD_LOCK.acquire(blocking=False):
            raise WBError("Уже выполняется загрузка WB; повторите после её завершения")
        try:
            return await self._load(query)
        finally:
            _LOAD_LOCK.release()

    async def _load(self, query: WBRequest) -> WBDataset:
        run_id = str(uuid4())
        result = WBDataset(
            run_id=run_id,
            dataset_id=run_id,
            kind=query.kind,
            mode=self.settings.mode,
            account_id=self.settings.account_id,
            period={"start": query.start, "end": query.end},
            status="unavailable",
        )
        parameters = query.model_dump(mode="json") | {
            "methodology_version": "wb-source-summary-v1",
            "timezone": "Europe/Moscow",
            "boundaries": "обе даты включительно",
            "source": "WB API",
        }
        if self.settings.mode == "mock":
            # Снимок хранит область демо, чтобы пустую историю не принять за ноль.
            parameters["mock_coverage"] = json.loads(
                (ASSETS / "demo.json").read_text(encoding="utf-8")
            )["period"]
            result.mock_coverage = AnalysisPeriod.model_validate(
                parameters["mock_coverage"]
            )
        await self.store.start(run_id, self.settings.mode, parameters)
        aggregator = WBAggregator(query)
        if self.settings.mode == "mock":
            result.warnings.append(
                "Демонстрационные синтетические данные WB: 23.11–06.12.2026. Не данные кабинета."
            )
        result.warnings.append(
            "Суммы по операциям не являются прибылью; себестоимость и сверка кабинета не подключены."
        )
        try:
            if (query.end - query.start).days >= 31:
                raise WBError("Одна загрузка ограничена 31 календарным днём")
            if (
                self.settings.mode == "live"
                and query.kind in ("orders", "sales")
                and (datetime.now(UTC).date() - query.start).days >= 90
            ):
                raise WBError(
                    "Период выходит за гарантированную историю оперативной статистики WB"
                )
            async with WBClient(self.settings) as client:
                client.next_request = self.next_request
                async for page in client.pages(query):
                    if result.rows + len(page.rows) > MAX_ROWS:
                        raise WBError(
                            "Достигнут предел 100000 строк на запуск; сузьте период"
                        )
                    await self.store.page(run_id, result.pages + 1, page.body)
                    result.pages += 1
                    await asyncio.to_thread(aggregator.add, page.rows)
                    result.rows += len(page.rows)
            result.status = "complete"
        except Exception as error:
            result.status = "partial" if result.pages else "unavailable"
            result.warnings.append(
                str(error)
                if isinstance(error, WBError)
                else "Ошибка контракта или обработки WB; результат не полный"
            )
        except BaseException:
            result.status = "partial" if result.pages else "unavailable"
            result.warnings.append("Загрузка прервана")
            await self.store.finish(run_id, result.status, result.model_dump_json())
            raise
        result.aggregates = aggregator.result()
        await self.store.finish(run_id, result.status, result.model_dump_json())
        return result
