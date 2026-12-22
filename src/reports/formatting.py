"""Текстовое представление точных значений и единиц отчётов."""

from decimal import Decimal


def unit_label(unit: str, currency: str | None = None) -> str:
    """Понятная единица без догадки о валюте кабинета или конвертации."""
    labels = {
        "RUB": "₽",
        "RUB/check": "₽/чек",
        "checks": "чеки",
        "units": "шт.",
        "item": "шт.",
        "units/check": "шт./чек",
        "documents": "документы",
        "hours": "ч",
        "account_statistics_currency": "валюта кабинета",
        "percent": "%",
        "check": "чеки",
        "client": "клиенты",
        "document": "документы",
        "hour": "ч",
        "items_per_check": "шт./чек",
        "items_per_hour": "шт./ч",
        "ratio": "",
    }
    # В финансовой группе currency может быть задана и для количества в штуках.
    if currency in {"units/check", "RUB/check", "checks", "units"}:
        return labels[currency]
    if unit in {
        "item",
        "units",
        "checks",
        "percent",
        "hours",
        "documents",
        "units/check",
    }:
        return labels[unit]
    monetary_rates = {
        "money_per_item": "шт.",
        "money_per_check": "чек",
        "money_per_document": "док.",
        "money_per_client": "клиент",
        "money_per_hour": "ч",
    }
    if unit in monetary_rates:
        return labels.get(currency, currency or "ден. ед.") + "/" + monetary_rates[unit]
    return labels.get(currency or unit, currency or labels.get(unit, unit))


def exact_label(value: Decimal | int, *, min_places: int = 0) -> str:
    """Отформатировать точное число для текста без float и округления."""
    number = Decimal(value)
    if not number.is_finite():
        return "недоступно"
    if abs(number.adjusted()) > 100:
        return str(number)
    text = format(number, ",f").replace(",", "\u202f").replace(".", ",")
    whole, _, fraction = text.partition(",")
    fraction = fraction.rstrip("0").ljust(min_places, "0")
    return whole + ("," + fraction if fraction else "")
