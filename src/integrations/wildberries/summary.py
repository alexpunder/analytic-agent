"""Прикладной сценарий недельной сводки WB из сохранённых страниц источника."""

import asyncio
import json
from collections.abc import Mapping
from contextlib import aclosing
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from src.analytics.contracts import AnalysisPeriod
from src.analytics.wb_methodology import get_wb_methodology
from src.analytics.wb_weekly import (
    MOSCOW,
    SourceKind,
    SourceReference,
    WeekAccumulator,
    WeeklySummaryResult,
    WeekSummary,
    compare_weeks,
    divide_decimal,
    iso_week_period,
    metric_value,
    year_ago_start,
)
from src.integrations.wildberries.contracts import validate_response
from src.integrations.wildberries.models import WBDataset, WBRequest
from src.integrations.wildberries.service import WBService

KINDS: tuple[SourceKind, ...] = ("orders", "sales", "finance")


class WBWeeklySummaryService:
    """Одна методика для mock/live, новый сбор либо чтение конкретных снимков."""

    def __init__(self, source: WBService):
        self.source = source

    async def collect(
        self, week_start: date, *, include_yoy: bool = False
    ) -> WeeklySummaryResult:
        """Загрузить две закрытые недели и рассчитать сводку без LLM.

        Args:
            week_start: Понедельник завершённой ISO-недели, Europe/Moscow.
            include_yoy: False по умолчанию. При True отдельно запросить ту же
                ISO-неделю предыдущего ISO-года; неделя 53 без пары недоступна.

        Returns:
            WeeklySummaryResult с текущей/предыдущей неделей, WoW и опциональным
            YoY, версиями и ссылками на сохранённые исходные запуски. Три операции
            идут последовательно за общий диапазон 14 дней; данные сохраняет
            WBService. Режим определяется settings, ключ не включает live сам.
            При ошибке источника возвращаются частичные/недоступные метрики.
            Сам сервис не сохраняет готовый отчёт; это делает WBReportService.

        Raises:
            ValueError: Неверная или незавершённая неделя.
            WBError: Другой сбор уже занял загрузчик WB.
            sqlite3.Error: Локальное хранилище недоступно.
        """
        today = datetime.now(MOSCOW).date()
        period = iso_week_period(week_start, as_of=today)
        runs = {}
        for kind in KINDS:
            result = await self.source.load(
                WBRequest(
                    kind=kind, start=week_start - timedelta(days=7), end=period.end
                )
            )
            runs[kind] = result.run_id
        old_runs = None
        old_start = year_ago_start(week_start)
        if include_yoy and old_start is not None:
            old_runs = {}
            for kind in KINDS:
                result = await self.source.load(
                    WBRequest(
                        kind=kind, start=old_start, end=old_start + timedelta(days=6)
                    )
                )
                old_runs[kind] = result.run_id
        return await self.from_saved(
            week_start, runs, previous_runs=runs, year_ago_runs=old_runs, as_of=today
        )

    async def from_saved(
        self,
        week_start: date,
        runs: Mapping[SourceKind, str],
        *,
        previous_runs: Mapping[SourceKind, str] | None = None,
        year_ago_runs: Mapping[SourceKind, str] | None = None,
        as_of: date | None = None,
    ) -> WeeklySummaryResult:
        """Рассчитать недели по своим сохранённым run ID без обновления и сети.

        Args:
            week_start: Понедельник закрытой недели.
            runs: Словарь orders/sales/finance → run_id источника. Пропущенный,
                чужой или несовместимый запуск даёт недоступную группу метрик.
                Источник должен покрывать всю неделю; допустим общий диапазон.
            previous_runs: Снимки предыдущей недели; None означает отсутствие
                истории, а не нулевую базу. Можно использовать те же двухнедельные ID.
            year_ago_runs: Снимки той же ISO-недели прошлого года, опционально.
            as_of: Сегодня в Москве; None использует текущее московское число.

        Returns:
            Типизированный результат с новым calculation_id, временем расчёта,
            mode/account, версией методики, значениями/причинами null и исходными
            run/dataset ID. Данные не перезагружаются; недоступные источники и
            несовместимые режимы/периоды не становятся нулями. Decimal читается
            без float; обход страниц порционный, ошибки контракта дают неполноту.

        Raises:
            ValueError: Неделя незавершена или start не понедельник.
            sqlite3.Error: Невозможно прочитать локальную базу.
        """
        today = as_of or datetime.now(MOSCOW).date()
        iso_week_period(week_start, as_of=today)
        current = await self._week(week_start, runs, today)
        previous = (
            await self._week(week_start - timedelta(days=7), previous_runs, today)
            if previous_runs is not None
            else None
        )
        old_start = year_ago_start(week_start)
        old = (
            await self._week(old_start, year_ago_runs, today)
            if old_start is not None and year_ago_runs is not None
            else None
        )
        return WeeklySummaryResult(
            calculation_id=str(uuid4()),
            calculated_at=datetime.now(UTC),
            methodology_version=get_wb_methodology().version,
            current=current,
            previous=previous,
            year_ago=old,
            wow=compare_weeks(current, previous),
            yoy=compare_weeks(
                current,
                old,
                reason="no_matching_iso_week"
                if old_start is None
                else "history_unavailable",
            ),
            limitations=[
                "Техническая методика не прошла live-сверку.",
                "Себестоимость, валовая маржа и операционная прибыль без внешних входов недоступны.",
                "Оперативная статистика предварительная; отмены отражают состояние снимка.",
                "Расходы — исходные суммы по операциям, не полный P&L.",
            ],
        )

    async def _read(self, kind, run_id, period, *, accumulator=None):
        acc = accumulator if accumulator is not None else WeekAccumulator(kind, period)
        reference = SourceReference(
            kind=kind, run_id=run_id, status="unavailable", reason="missing_source"
        )
        if run_id is None:
            return acc, reference, []
        saved = await self.source.store.get(run_id)
        if saved is None or saved["result"] is None:
            reference.reason = "missing_or_unfinished_source"
            return acc, reference, []
        try:
            dataset = WBDataset.model_validate(saved["result"])
            params = saved["parameters"]
            request = WBRequest.model_validate(params)
            if (
                dataset.kind != kind
                or dataset.run_id != run_id
                or dataset.account_id != self.source.settings.account_id
                or dataset.mode != self.source.settings.mode
                or saved["mode"] != dataset.mode
                or dataset.timezone != "Europe/Moscow"
                or dataset.retrieved_at.utcoffset() is None
                or dataset.methodology_version != "wb-source-summary-v1"
                or params.get("kind") != kind
                or request.start != dataset.period.start
                or request.end != dataset.period.end
                or (kind == "finance" and params.get("period", "weekly") != "weekly")
                or dataset.period.start > period.start
                or dataset.period.end < period.end
            ):
                raise ValueError("Несовместимый источник")
        except (ValueError, KeyError, TypeError):
            reference.reason = "incompatible_source"
            return acc, reference, []
        if dataset.mode == "mock":
            try:
                coverage = AnalysisPeriod.model_validate(params["mock_coverage"])
            except (KeyError, ValueError, TypeError):
                reference.reason = "mock_coverage_unknown"
                return acc, reference, dataset.warnings
            if coverage.start > period.start or coverage.end < period.end:
                reference.reason = "mock_period_unavailable"
                return acc, reference, dataset.warnings
        reference.dataset_id = dataset.dataset_id
        reference.retrieved_at = dataset.retrieved_at
        reference.source_period = dataset.period
        reference.source_methodology_version = dataset.methodology_version
        reference.status = (
            dataset.status if saved["status"] == dataset.status else "partial"
        )
        reference.reason = (
            None if reference.status == "complete" else "incomplete_source"
        )
        number = 0
        try:
            async with aclosing(self.source.store.iter_pages(run_id)) as pages:
                async for index, body in pages:
                    if index != number + 1:
                        raise ValueError("Пропущенная страница")
                    rows = await asyncio.to_thread(_decode_page, kind, body)
                    await asyncio.to_thread(acc.add, rows)
                    number = index
            if number != dataset.pages or acc.read_rows != dataset.rows:
                raise ValueError("Число страниц/строк не соответствует снимку")
        except (ValueError, TypeError, KeyError):
            reference.status = "partial"
            reference.reason = "invalid_or_missing_pages"
        return acc, reference, dataset.warnings

    async def _week(self, start, runs, today):
        period = iso_week_period(start, as_of=today)
        sources, operational, finance, expenses, warnings = [], {}, {}, {}, set()
        for kind in KINDS:
            acc, reference, source_warnings = await self._read(
                kind, runs.get(kind), period
            )
            sources.append(reference)
            warnings.update(source_warnings)
            warnings.update(acc.problems)
            if acc.currency_problems and any(acc.currency_problems.values()):
                warnings.add("Есть неподдержанные входы финансовых метрик")
            if kind == "finance":
                finance, expenses = acc.financial_metrics(reference)
            else:
                operational.update(acc.metrics(reference))
        unavailable = {
            m.id: metric_value(
                m.id, None, status="unavailable", reason="missing_external_inputs"
            )
            for m in get_wb_methodology().metrics
            if m.availability == "requires_inputs"
        }
        if not finance:
            warnings.add(
                "Валюта и финансовые показатели не определены: нет подходящих финансовых строк"
            )
            for name in (
                "financial_sale_units",
                "financial_return_units",
                "net_realized_units",
                "revenue_before_spp",
                "average_realized_price",
            ):
                unavailable[name] = metric_value(
                    name, None, status="unavailable", reason="no_financial_currency"
                )
        # Отношение единиц безопасно только для единственной финансовой валюты.
        for values in finance.values():
            units, orders = values["net_realized_units"], operational["orders_units"]
            reason = units.reason or orders.reason
            if len(finance) != 1:
                reason = "multiple_financial_currencies"
            if reason:
                values["realization_to_orders_ratio"] = metric_value(
                    "realization_to_orders_ratio", None, status="partial", reason=reason
                )
            elif orders.value <= 0 or units.value < 0:
                values["realization_to_orders_ratio"] = metric_value(
                    "realization_to_orders_ratio",
                    None,
                    status="undefined",
                    reason="non_positive_orders_or_negative_realization",
                )
            else:
                values["realization_to_orders_ratio"] = metric_value(
                    "realization_to_orders_ratio",
                    divide_decimal(units.value * 100, orders.value),
                )
        metrics = list(operational.values()) + [
            v for group in finance.values() for v in group.values()
        ]
        metrics.extend(
            v
            for groups in expenses.values()
            for group in groups.values()
            for v in group.values()
        )
        broken = any(m.status in ("partial", "unavailable") for m in metrics)
        broken = broken or not finance or any(s.status != "complete" for s in sources)
        status = (
            "unavailable"
            if all(s.status == "unavailable" for s in sources)
            else "partial"
            if broken
            else "complete"
        )
        iso_year, iso_week, _ = start.isocalendar()
        return WeekSummary(
            period=period,
            iso_year=iso_year,
            iso_week=iso_week,
            methodology_version=get_wb_methodology().version,
            account_id=self.source.settings.account_id,
            mode=self.source.settings.mode,
            status=status,
            sources=sources,
            operational=operational,
            finance=finance,
            expense_groups=expenses,
            unavailable_metrics=unavailable,
            warnings=sorted(warnings),
        )


def _decode_page(kind: SourceKind, body: str) -> list[dict]:
    rows = json.loads(body, parse_float=Decimal)
    validate_response(kind, rows)
    return rows
