"""Неизменяемый снимок WB-отчёта и воспроизводимые данные его графиков."""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, Field
from pydantic_ai.messages import ModelRequest, ToolReturnPart

from src.analytics.wb_grounding import POLICY_VERSION, build_wb_answer
from src.analytics.wb_views import WBProductView, WBSummaryView, summary_view
from src.analytics.wb_weekly import MOSCOW, WeeklySummaryResult, iso_week_period
from src.integrations.wildberries.products import WBProductService
from src.integrations.wildberries.summary import WBWeeklySummaryService

if TYPE_CHECKING:
    from src.reports.store import WBReportStore


class ChartPoint(BaseModel):
    label: str
    period: str
    value: int | Decimal
    exact: str


class ReportChart(BaseModel):
    title: str
    unit: str
    currency: str | None = None
    points: list[ChartPoint]


class WBReport(BaseModel):
    """Снимок версии: точные значения, готовый текст, источники и проекции графиков."""

    schema_version: Literal[1] = 1
    report_id: str
    revision: int = Field(ge=1)
    parent_id: str | None = None
    created_at: AwareDatetime
    include_yoy: bool
    presentation_version: str = POLICY_VERSION
    summary: WBSummaryView
    calculation: WeeklySummaryResult
    products: list[WBProductView]
    markdown: str
    charts: list[ReportChart]
    limitations: list[str]


def report_charts(
    summary: WBSummaryView, products: list[WBProductView]
) -> list[ReportChart]:
    """Подготовить графики без пересчёта денег и без подстановки null в ноль.

    Каждая метрика и валюта имеют собственную шкалу. Частичные значения исключены;
    точная строка сохраняется рядом с числом. Преобразование в float допустимо лишь
    на границе браузерного отображения, а не для расчётов или хранения денег.
    """
    charts = []
    for metric in summary.metrics:
        if metric.id not in {
            "orders_units",
            "net_realized_units",
            "revenue_before_spp",
        }:
            continue
        points = []
        for label, point in (
            ("Предыдущая неделя", metric.previous),
            ("Текущая неделя", metric.current),
            ("Та же ISO-неделя прошлого года", metric.year_ago),
        ):
            if point and point.status == "available" and point.value is not None:
                points.append(
                    ChartPoint(
                        label=metric.title,
                        period=label,
                        value=point.value,
                        exact=str(point.value),
                    )
                )
        if points:
            charts.append(
                ReportChart(
                    title=metric.title,
                    unit=metric.unit,
                    currency=metric.currency,
                    points=points,
                )
            )
    for view in products:
        points = [
            ChartPoint(
                label=f"nmId {p.nm_id}",
                period="Текущая неделя",
                value=p.revenue_before_spp.value,
                exact=str(p.revenue_before_spp.value),
            )
            for p in view.products
            if p.revenue_before_spp.status == "available"
            and p.revenue_before_spp.value is not None
        ]
        if points:
            charts.append(
                ReportChart(
                    title="Товары по реализации до СПП"
                    if view.ranking_complete
                    else "Товары по ID — полнота рейтинга не подтверждена",
                    unit="money",
                    currency=view.currency,
                    points=points,
                )
            )
    return charts


class WBReportService:
    """Сбор по явному действию; открытие готового отчёта обслуживает только store."""

    def __init__(self, summary: WBWeeklySummaryService, store: "WBReportStore"):
        self.summary, self.store = summary, store

    async def create(
        self,
        week_start: date,
        *,
        include_yoy: bool = False,
        parent_id: str | None = None,
    ) -> WBReport:
        """Собрать и сохранить новую версию из WB API либо mock, без модели.

        Args:
            week_start: Понедельник закрытой недели в Москве; демо 2026-11-30.
            include_yoy: Запросить сопоставимую ISO-неделю прошлого года отдельно.
            parent_id: ID открытого отчёта при обновлении; должен принадлежать
                тому же владельцу, кабинету, режиму, неделе и настройке YoY.

        Returns:
            Неизменяемый снимок с revision, исходным расчётом, источниками,
            таблицами, графиками и ограничениями. Повторный запуск всегда новый:
            кеша нет. До сетевых запросов сохраняется статус running; исключение
            даёт failed, прерванный процесс оставляет распознаваемый running.
            Недоступные данные сохраняются как отчёт с явным статусом источников.
            Товарные проекции читают те же sources без дополнительного WB API.

        Raises:
            ValueError: Неверная неделя, отключённая интеграция или чужой parent.
            Exception: Сбой получения/расчёта/сохранения; детали не пишутся в отчёт.
        """
        settings = self.summary.source.settings
        if not settings.enabled:
            raise ValueError("WB-интеграция отключена")
        iso_week_period(week_start, as_of=datetime.now(MOSCOW).date())
        if parent_id:
            parent = await self.store.get(parent_id)
            if (
                parent is None
                or parent.summary.period.start != week_start
                or parent.include_yoy != include_yoy
            ):
                raise ValueError("Исходный отчёт недоступен или параметры отличаются")
        report_id = str(uuid4())
        revision = await self.store.start(report_id, week_start, include_yoy, parent_id)
        try:
            calculation = await self.summary.collect(
                week_start, include_yoy=include_yoy
            )
            view = summary_view(calculation)
            product_service = WBProductService(self.summary)
            first = await product_service.from_saved(week_start, view.sources)
            products = [first]
            if first.currency is None and first.available_currencies:
                products = [
                    await product_service.from_saved(
                        week_start, view.sources, currency=c
                    )
                    for c in first.available_currencies[:3]
                ]
            answer = build_wb_answer(
                [
                    ModelRequest(
                        parts=[
                            ToolReturnPart(
                                "get_wb_summary",
                                view.model_dump(mode="json"),
                                "summary",
                            ),
                            *[
                                ToolReturnPart(
                                    "get_wb_product_breakdown",
                                    p.model_dump(mode="json"),
                                    f"products-{i}",
                                )
                                for i, p in enumerate(products)
                            ],
                        ]
                    )
                ]
            )
            limitations = [
                "WB-блок прямого API; не полный отчёт компании и не P&L.",
                "Себестоимость, маржа и операционная прибыль без внешних входов недоступны.",
                "Графики показывают только подтверждённые точки; пропуск не означает ноль.",
                "Товары WB не заменяют топ-5 Розницы/ИМ. Не более трёх валют и пяти товаров на валюту.",
                *calculation.limitations,
            ]
            report = WBReport(
                report_id=report_id,
                revision=revision,
                parent_id=parent_id,
                created_at=datetime.now(UTC),
                include_yoy=include_yoy,
                summary=view,
                calculation=calculation,
                products=products,
                markdown=answer.text,
                charts=report_charts(view, products),
                limitations=limitations,
            )
            # Внутренние exact_value нужны только для вычислений и исключены
            # контрактом MetricValue из JSON. Возвращаем именно сохранённый снимок.
            report = WBReport.model_validate_json(report.model_dump_json())
            await self.store.finish(report)
            return report
        except Exception:
            await self.store.fail(report_id)
            raise
