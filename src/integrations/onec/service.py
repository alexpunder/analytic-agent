"""Ограниченная загрузка технических данных 1С; не бизнес-аналитика УНФ."""

import asyncio
import hashlib
import json
import threading
from datetime import UTC, datetime
from uuid import uuid4

from src.integrations.onec.client import OneCClient, OneCError
from src.integrations.onec.config import OneCSettings
from src.integrations.onec.models import OneCRequest, OneCResult
from src.integrations.onec.store import OneCStore

_LOAD_LOCK = threading.Lock()


class OneCService:
    def __init__(self, settings: OneCSettings, owner_id: str = "local"):
        self.settings = settings
        self.store = OneCStore(
            settings.database_path, owner_id, settings.database_id, settings.mode
        )

    async def load(self, query: OneCRequest) -> OneCResult:
        """Создать новый снимок выбранной операции без LLM и изменения базы 1С.

        Args:
            query: metadata_list с meta_type/name_mask, metadata_detail с filter
                либо query с известным template_id. На этом этапе есть только
                два технических SELECT без параметров бизнес-объектов/периода.

        Returns:
            ID нового запуска/набора, режим, база, версия контракта/запроса,
            hash параметров, время, число сохранённых страниц/строк, до 5 примеров
            и полнота. complete означает загрузку выбранного подмножества,
            не проверенный профиль компании. Ошибки/лимиты дают unavailable или
            partial; пустой complete не означает нулевые продажи компании.
            Детали метаданных всегда partial до проверки секций/типов ONEC-003.
            Полные исходные JSON-страницы сохраняются локально. Повторный запуск
            создаёт новый ID; постраничная запись идемпотентна. Кеша и повторов
            запросов после ошибок нет; таймаут не доказывает остановку в 1С.

        Raises:
            OneCError: Интеграция выключена или уже занята другой загрузкой.
                Неподтверждённый live-профиль
                сохраняется как unavailable без сетевого запроса.
            sqlite3.Error: Хранилище недоступно; незавершённый running распознаётся.
        """
        if not _LOAD_LOCK.acquire(blocking=False):
            raise OneCError("busy")
        try:
            return await self._load(query)
        finally:
            _LOAD_LOCK.release()

    async def _load(self, query: OneCRequest) -> OneCResult:
        if not self.settings.enabled:
            raise OneCError("disabled")
        parameters = {
            "request": query.model_dump(mode="json", exclude_none=True),
            "limits": {
                key: getattr(self.settings, key)
                for key in (
                    "page_size",
                    "max_pages",
                    "max_rows",
                    "max_response_bytes",
                    "max_total_bytes",
                    "timeout_seconds",
                    "total_timeout_seconds",
                )
            },
        }
        encoded = json.dumps(
            parameters, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        run_id = str(uuid4())
        result = OneCResult(
            run_id=run_id,
            dataset_id=run_id,
            kind=query.kind,
            mode=self.settings.mode,
            database_id=self.settings.database_id,
            parameters_hash=hashlib.sha256(encoded.encode()).hexdigest(),
            query_version=query.template_id,
            retrieved_at=datetime.now(UTC),
        )
        await self.store.start(result, parameters)
        if result.mode == "mock":
            result.warnings.append(
                "Синтетический контракт, не метаданные и не показатели УНФ компании."
            )
        result.warnings.append(
            "Профиль базы и версия установленного коннектора не подтверждены."
        )
        seen, offset, expected_count = set(), 0, None
        client = OneCClient(self.settings)
        try:
            async with asyncio.timeout(self.settings.total_timeout_seconds):
                async with client:
                    for number in range(1, self.settings.max_pages + 1):
                        page = await client.fetch(query, offset=offset)
                        # Сохраняется только прошедшая контракт страница, не тело ошибки.
                        await self.store.page(run_id, number, page.body)
                        result.pages += 1
                        if query.kind == "metadata_list":
                            if (
                                expected_count is not None
                                and page.total_count != expected_count
                            ):
                                raise OneCError("pagination")
                            expected_count = page.total_count
                        for row in page.rows:
                            if query.kind == "metadata_list":
                                key = row["ПолноеИмя"]
                                if key in seen:
                                    raise OneCError("pagination")
                                seen.add(key)
                            if result.rows >= self.settings.max_rows:
                                raise OneCError("rows")
                            result.rows += 1
                            if len(result.preview) < 5:
                                result.preview.append(row)
                        if page.partial_reason:
                            result.warnings.append(page.partial_reason)
                            result.status = "partial"
                            break
                        if not page.has_more:
                            result.status = "complete"
                            break
                        if result.rows >= self.settings.max_rows:
                            raise OneCError("rows")
                        offset = page.next_offset
                    else:
                        raise OneCError("pagination")
        except (OneCError, TimeoutError) as error:
            code = error.code if isinstance(error, OneCError) else "timeout"
            result.warnings.append(code)
            result.status = "partial" if result.pages else "unavailable"
        result.bytes_received = client.bytes_received
        result.finished_at = datetime.now(UTC)
        # Decimal в preview сериализуется строкой; точные исходные числа остаются
        # в raw pages. Свежий результат идентичен повторно прочитанному снимку.
        result = OneCResult.model_validate_json(result.model_dump_json())
        await self.store.finish(result)
        return result
