"""Ограниченные агрегаты WB; методика wb-source-summary-v1, без полного P&L."""

from datetime import date
from decimal import Decimal
from typing import Any

from src.integrations.wildberries.models import FinanceRow, OrderRow, SaleRow, WBRequest


class WBAggregator:
    def __init__(self, query: WBRequest):
        self.query = query
        self.groups: dict[str, dict[str, Any]] = {}
        self.seen: dict[tuple, str] = {}
        self.duplicates = 0
        self.selected = 0
        self.report_index: list[dict[str, Any]] = []

    def add(self, rows: list[dict]) -> None:
        for raw in rows:
            kind = self.query.kind
            if kind in ("finance", "report_details"):
                row = FinanceRow.model_validate(raw)
                key = (row.reportId, row.rrdId)
                event_date = row.rrDate
                group = f"{row.currency} | {row.docTypeName} | {row.sellerOperName}"
                values = {
                    name: Decimal(raw[name])
                    for name in (
                        "retailAmount",
                        "forPay",
                        "ppvzSalesCommission",
                        "acquiringFee",
                        "deliveryService",
                        "paidStorage",
                        "paidAcceptance",
                        "deduction",
                        "penalty",
                        "additionalPayment",
                    )
                }
                if any(not value.is_finite() for value in values.values()):
                    raise ValueError("Нечисловая денежная сумма WB")
            elif kind in ("orders", "sales"):
                row = (
                    OrderRow.model_validate(raw)
                    if kind == "orders"
                    else SaleRow.model_validate(raw)
                )
                key = (raw["srid"],) if kind == "orders" else (raw["saleID"],)
                event_date = date.fromisoformat(raw["date"][:10])
                group = (
                    ("cancelled" if row.isCancel else "ordered")
                    if kind == "orders"
                    else (
                        "sale"
                        if row.saleID.startswith("S")
                        else "return"
                        if row.saleID.startswith("R")
                        else "unknown"
                    )
                )
                values = {"priceWithDisc": row.priceWithDisc}
                if kind == "sales":
                    values["forPay"] = row.forPay
            else:
                key = (raw["reportId"],)
                event_date = self.query.start
                group, values = raw["currency"], {}
            if key in self.seen:
                if (
                    kind in ("orders", "sales")
                    and self.seen[key] != raw["lastChangeDate"]
                ):
                    raise ValueError("Состояние события изменилось во время загрузки")
                self.duplicates += 1
                continue
            self.seen[key] = raw.get("lastChangeDate", "")
            if not self.query.start <= event_date <= self.query.end:
                continue
            self.selected += 1
            if kind == "reports" and len(self.report_index) < 20:
                self.report_index.append(
                    {
                        key: raw[key]
                        for key in (
                            "reportId",
                            "dateFrom",
                            "dateTo",
                            "currency",
                            "retailAmountSum",
                            "forPaySum",
                            "bankPaymentSum",
                        )
                    }
                )
            if group not in self.groups and len(self.groups) >= 50:
                raise ValueError("Слишком много групп; сузьте период")
            item = self.groups.setdefault(group, {"rows": 0, "sums": {}})
            item["rows"] += 1
            for name, value in values.items():
                item["sums"][name] = item["sums"].get(name, Decimal(0)) + value

    def result(self) -> dict:
        return {
            "selected_rows": self.selected,
            "order_counts": (
                {
                    "orders_total_including_cancelled": self.selected,
                    "cancelled_orders": self.groups.get("cancelled", {}).get("rows", 0),
                    "orders_without_cancellation": self.groups.get("ordered", {}).get(
                        "rows", 0
                    ),
                    "unit": "Одна строка WB — одна заказанная единица товара, не покупательская корзина",
                }
                if self.query.kind == "orders"
                else None
            ),
            "duplicate_rows_skipped": self.duplicates,
            "report_index": self.report_index,
            "report_index_truncated": self.query.kind == "reports"
            and self.selected > len(self.report_index),
            "groups": {
                name: {
                    "rows": item["rows"],
                    "sums": {key: str(value) for key, value in item["sums"].items()},
                }
                for name, item in self.groups.items()
            },
            "meaning": "Суммы полей источника по типам операций, без изменения знаков, без расчёта прибыли. Финансы отобраны по rrDate; оперативные события — по date.",
        }
