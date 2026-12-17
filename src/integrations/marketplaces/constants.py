"""Версии проекций и выбранные пути API; ставки и финансовые формулы сюда не входят."""

from datetime import date
from types import MappingProxyType

PLAN_VERSION = "marketplace-preparation-v2"
NATIVE_SOURCE_VERSION = "native-analytics-preparation-v1"
OZON_FINANCE_VERSION = "ozon-finance-transport-v1"
OZON_ACCRUAL_MIN_DATE = date(2022, 1, 1)

OZON_METHODS = MappingProxyType(
    {
        "analytics": "/v1/analytics/data",
        "accrual_types": "/v1/finance/accrual/types",
        "accrual_day": "/v1/finance/accrual/by-day",
        "accrual_postings": "/v1/finance/accrual/postings",
        "realization_list": "/v1/report/finance/realization/list",
        "realization_create": "/v1/report/finance/realization/number/create",
        "realization_postings_create": "/v1/report/finance/realization/number/posting/create",
        "report_info": "/v1/report/info",
    }
)
EXCLUDED_OZON_METHODS = (
    "/v3/finance/transaction/list",
    "/v3/finance/transaction/totals",
    "/v2/finance/realization",
)
