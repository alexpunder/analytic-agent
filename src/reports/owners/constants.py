"""Структурные ID, единицы, версии и лимиты; не ставки/коэффициенты бизнеса."""

from enum import StrEnum
from types import MappingProxyType

SCHEMA_VERSION = 1
LAYOUT_VERSION = "owners-layout-v1"
ANALYSIS_POLICY_VERSION = "owners-facts-v1"
METHODOLOGY_VERSION = "owners-demo-methodology-v1"
SCENARIO_VERSION = "analytics-scenarios-v1"
PROVIDER_ADAPTER_VERSION = "owners-adapters-v1"
DEMO_REVENUE_SEMANTICS = "demo-net-revenue-after-seller-discount-v1"
DEMO_CURRENCY = "RUB"
DEMO_COST_BASIS = "synthetic-channel-cost-v1"
RATIO_PLACES = 2
CALCULATION_PRECISION = 64
TIMEZONE = "Europe/Moscow"
MAX_SOURCES = 100
MAX_SERIES = 32
MAX_ROWS = 100
TOP_PRODUCTS = 5
MAX_FACTS = 100
FACTS_PER_SECTION = 6
SUMMARY_FACTS_LIMIT = 9
ECONOMIC_METRICS = (
    "revenue",
    "cost",
    "gross_margin",
    "margin_percent",
    "operating_profit",
)
RETAIL_METRICS = ("revenue", "sale_checks", "units", "average_check", "items_per_check")
COMMERCIAL_METRICS = (
    "revenue",
    "shipment_documents",
    "units",
    "clients",
    "average_shipment",
    "revenue_per_client",
    "top5_share",
)
MARKETPLACE_METRICS = (
    "revenue",
    "orders_units",
    "orders_value",
    "realized_units",
    "realization_to_orders",
    "average_price",
)
RASK_METRICS = (
    "rask_cost",
    "rask_gross_margin",
    "rask_margin_percent",
    "rask_operating_profit",
    "rask_ebitda",
    "rask_marketplace_stock",
)
PRODUCTION_METRICS = (
    "output_units",
    "hours",
    "productivity",
    "estimated_labor",
    "labor_per_item",
)


class SectionId(StrEnum):
    SUMMARY = "summary"
    CHANNEL_ECONOMICS = "channel_economics"
    RETAIL = "retail"
    MARKETPLACES = "marketplaces"
    COMMERCIAL_CHANNELS = "commercial_channels"
    PRODUCTION_PRODUCTS = "production_products"
    METHODOLOGY = "methodology"


class ChannelId(StrEnum):
    RETAIL = "retail"
    ONLINE = "online"
    WHOLESALE = "wholesale"
    GOLDEN_APPLE = "golden_apple"
    WB = "wb"
    OZON = "ozon"
    YANDEX = "yandex"
    # Устаревший идентификатор нужен для чтения ранее выпущенных снимков.
    LAMODA = "lamoda"


class Unit(StrEnum):
    MONEY = "money"
    ITEM = "item"
    CHECK = "check"
    DOCUMENT = "document"
    CLIENT = "client"
    HOUR = "hour"
    PERCENT = "percent"
    MONEY_PER_CHECK = "money_per_check"
    ITEMS_PER_CHECK = "items_per_check"
    MONEY_PER_ITEM = "money_per_item"
    MONEY_PER_DOCUMENT = "money_per_document"
    MONEY_PER_CLIENT = "money_per_client"
    ITEMS_PER_HOUR = "items_per_hour"
    MONEY_PER_HOUR = "money_per_hour"
    RATIO = "ratio"


MONETARY_UNITS = frozenset(
    {
        Unit.MONEY,
        Unit.MONEY_PER_CHECK,
        Unit.MONEY_PER_ITEM,
        Unit.MONEY_PER_DOCUMENT,
        Unit.MONEY_PER_CLIENT,
        Unit.MONEY_PER_HOUR,
    }
)
SECTION_ORDER = tuple(SectionId)
SECTION_TITLES = MappingProxyType(
    dict(
        zip(
            SECTION_ORDER,
            (
                "Главное за неделю",
                "Каналы: выручка и маржа",
                "Розница по магазинам",
                "Маркетплейсы",
                "Интернет-магазин, опт и ЗЯ",
                "Производство и товары",
                "Источники и методика",
            ),
            strict=True,
        )
    )
)
MVP_CHANNELS = tuple(channel for channel in ChannelId if channel != ChannelId.LAMODA)
MARKETPLACE_CHANNELS = frozenset({ChannelId.WB, ChannelId.OZON, ChannelId.YANDEX})
COMMERCIAL_CHANNELS = frozenset(
    {ChannelId.ONLINE, ChannelId.WHOLESALE, ChannelId.GOLDEN_APPLE}
)
COST_REVENUE_MISMATCH = "cost_revenue_mismatch"
COST_LIMITATIONS = MappingProxyType(
    {
        COST_REVENUE_MISMATCH: "Сумма товарных строк расходится с выручкой канала",
        "cost_sku_unpriced": "Для части товаров нужна подтверждённая карточка или единица измерения",
        "cost_indirect_basis_missing": "Для непрямой оценки нет базы средней доли себестоимости",
    }
)
METRIC_SPECS = MappingProxyType(
    {
        "revenue": ("Выручка", Unit.MONEY),
        "covered_revenue": ("Выручка по доступным рабочим каналам", Unit.MONEY),
        "onec_shipment_revenue": ("Сумма отгрузок 1С · ИМ, опт и ЗЯ", Unit.MONEY),
        "physical_stock": ("Физический остаток", Unit.ITEM),
        "cost": ("Себестоимость", Unit.MONEY),
        "gross_margin": ("Валовая маржа", Unit.MONEY),
        "margin_percent": ("Маржинальность", Unit.PERCENT),
        "operating_profit": ("Операционная прибыль", Unit.MONEY),
        "cost_covered_rows": ("Себестоимость по оценённым строкам", Unit.MONEY),
        "gross_margin_covered_rows": ("Валовая маржа по оценённым строкам", Unit.MONEY),
        "margin_percent_covered_rows": (
            "Маржинальность по оценённым строкам",
            Unit.PERCENT,
        ),
        "cost_revenue_coverage": (
            "Покрытие положительной выручки оценкой",
            Unit.PERCENT,
        ),
        "sale_checks": ("Чеки продажи", Unit.CHECK),
        "units": ("Товарные единицы", Unit.ITEM),
        "average_check": ("Средний чек", Unit.MONEY_PER_CHECK),
        "items_per_check": ("Товаров в чеке", Unit.ITEMS_PER_CHECK),
        "orders_units": ("Заказы в штуках", Unit.ITEM),
        "orders_value": ("Сумма заказов", Unit.MONEY),
        "delivered_units": ("Доставлено за период", Unit.ITEM),
        "returned_units": ("Возвращено за период", Unit.ITEM),
        "delivered_value": ("Сумма доставок по данным воронки", Unit.MONEY),
        "realization_after_all_discounts": (
            "Нетто-реализация с учётом всех скидок",
            Unit.MONEY,
        ),
        "accrual_net_rub": ("Нетто начислений Ozon в RUB", Unit.MONEY),
        "realized_units": ("Реализация в штуках", Unit.ITEM),
        "realization_to_orders": ("Реализация к заказам за неделю", Unit.PERCENT),
        "average_price": ("Средняя цена", Unit.MONEY_PER_ITEM),
        "shipment_documents": ("Документы отгрузки", Unit.DOCUMENT),
        "clients": ("Клиенты", Unit.CLIENT),
        "average_shipment": ("Средняя отгрузка", Unit.MONEY_PER_DOCUMENT),
        "revenue_per_client": ("Выручка на клиента", Unit.MONEY_PER_CLIENT),
        "top5_share": ("Доля пяти крупнейших клиентов", Unit.PERCENT),
        "output_units": ("Выпуск", Unit.ITEM),
        "recorded_output_units": ("Выпуск по учтённым строкам 1С", Unit.ITEM),
        "production_order_assemblies": (
            "Проведённые сборки по заказам производства",
            Unit.DOCUMENT,
        ),
        "hours": ("Рабочие часы", Unit.HOUR),
        "recorded_hours": ("Учтённые часы", Unit.HOUR),
        "timesheet_unallocated_hours": (
            "Часы табеля без привязки к участку",
            Unit.HOUR,
        ),
        "timesheet_reference_hours": ("Часы в контрольном отчёте", Unit.HOUR),
        "timesheet_reference_delta": ("Табель минус контрольный отчёт", Unit.HOUR),
        "recorded_productivity": (
            "Выработка по учтённому выпуску и часам",
            Unit.ITEMS_PER_HOUR,
        ),
        "recorded_labor": ("Оценка оплаты по учтённым часам", Unit.MONEY),
        "recorded_labor_per_item": (
            "Оценка оплаты на штуку по учтённому выпуску и часам",
            Unit.MONEY_PER_ITEM,
        ),
        "productivity": ("Производительность", Unit.ITEMS_PER_HOUR),
        "estimated_labor": ("Оценка прямой оплаты труда", Unit.MONEY),
        "labor_per_item": ("Оценка труда на единицу", Unit.MONEY_PER_ITEM),
        "expense_logistics": ("Логистика площадки", Unit.MONEY),
        "expense_storage": ("Хранение", Unit.MONEY),
        "expense_acceptance": ("Приёмка", Unit.MONEY),
        "expense_penalties": ("Штрафы", Unit.MONEY),
        "expense_deductions": ("Удержания", Unit.MONEY),
        "expense_remuneration_adjustment": ("Корректировка вознаграждения", Unit.MONEY),
        "expense_sales_commission": ("Комиссия площадки", Unit.MONEY),
        "expense_acquiring": ("Эквайринг", Unit.MONEY),
        "expense_rask_advertising": ("Реклама по данным Раска", Unit.MONEY),
        "expense_rask_tax": ("Налог по данным Раска", Unit.MONEY),
        "rask_cost": ("Себестоимость по данным Раска", Unit.MONEY),
        "rask_gross_margin": ("Валовая маржа по базе Раска", Unit.MONEY),
        "rask_margin_percent": ("Маржинальность по базе Раска", Unit.PERCENT),
        "rask_operating_profit": ("Операционная прибыль по данным Раска", Unit.MONEY),
        "rask_ebitda": ("Операционная прибыль (EBITDA) из ОПиУ Раска", Unit.MONEY),
        "rask_marketplace_stock": (
            "Остаток на складах площадки по данным Раска",
            Unit.ITEM,
        ),
    }
)


class ScenarioId(StrEnum):
    OWNERS_WEEKLY = "owners_weekly"
    WB_WEEKLY = "wb_weekly"
    RETAIL_STORES = "retail_stores"


class DemoScenario(StrEnum):
    FULL = "full_demo"
    MISSING_SOURCE = "missing_source"
    PARTIAL = "partial_data"
    ZERO_BASE = "zero_base"
    INCOMPATIBLE = "incompatible_definition"
