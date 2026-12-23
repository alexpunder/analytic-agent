"""Общие подписи экрана и письма с отчётом руководителя."""

from src.reports.formatting import exact_label
from src.reports.owners.constants import COST_LIMITATIONS, ChannelId
from src.reports.owners.models import MetricChange, ReportMetric

REPORT_QUERY_KEY = "owner_report"

CHANNELS = {
    ChannelId.RETAIL: "Розница",
    ChannelId.ONLINE: "Интернет-магазин",
    ChannelId.WHOLESALE: "Опт",
    ChannelId.GOLDEN_APPLE: "Золотое яблоко",
    ChannelId.WB: "Wildberries",
    ChannelId.OZON: "Ozon",
    ChannelId.YANDEX: "Яндекс Маркет",
    ChannelId.LAMODA: "Ламода",
}
DATA_STATES = {
    "complete": "Данные доступны",
    "partial": "Данные частичные",
    "unavailable": "Данные недоступны",
}
ORIGINS = {
    "computed_from_mock": "Расчёт на демонстрационных данных",
    "synthetic_stub": "Синтетический вход",
    "unavailable": "Источник недоступен",
    "computed_from_live": "Расчёт по рабочим данным",
}


def change_label(change: MetricChange | None) -> str:
    """Форматировать сохранённое абсолютное и процентное изменение."""
    if change is None or change.absolute is None:
        return "—"
    percent = (
        exact_label(change.percent) + " %"
        if change.percent is not None
        else "процент недоступен"
    )
    return f"{exact_label(change.absolute)} ({percent})"


def limitation_label(reason: str, *, fallback: str | None = None) -> str:
    """Расшифровать код ограничения или сохранить исходное описание."""
    return {
        **COST_LIMITATIONS,
        "selected_demo_channels_only; not verified company coverage": (
            "Итог включает только выбранные демонстрационные каналы. "
            "Охват выручки компании требует проверки"
        ),
        "source_missing": "Нет источника за этот период",
        "source_not_complete": "Источник загружен частично или недоступен",
        "metric_missing": "Источник не предоставил этот показатель",
        "zero_denominator": "Нулевая база для расчёта",
        "negative_units": "Отрицательное количество после возвратов",
        "incompatible_definition": "Определение показателя не совпадает с методикой",
        "manual_realization_missing": "Нет строк реализации из ручного файла за эту неделю",
        "cost_card_missing": "Для SKU нет действующей карточки калькулятора",
        "cost_event_coverage_mismatch": "Строки себестоимости покрывают другой набор событий",
        "return_original_date_missing": "Нет даты исходной продажи для возврата",
        "manual_revenue_mismatch": "Сумма реализации в файле расходится со снимком",
        "manual_units_mismatch": "Количество в файле расходится со снимком",
        "profit_expenses_incomplete": "Нет полного реестра расходов площадки и налогов",
        "full_pnl_unavailable": "Нет согласованной базы для расчёта прибыли",
        "weekly_revenue_scope_incomplete": "Не все каналы предоставили выручку в принятой денежной базе за этот период",
    }.get(reason, reason if fallback is None else fallback)


def missing_reason(metric: ReportMetric) -> str:
    """Показать причину пропуска из сохранённой метрики."""
    if metric.value is not None:
        return ""
    return limitation_label(metric.reason or "", fallback="См. ограничения раздела")
