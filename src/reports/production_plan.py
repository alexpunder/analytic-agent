"""Локальные версии плана и подтверждение пользователем."""

import hashlib
import re
from datetime import UTC, datetime
from html import escape

from pydantic import AwareDatetime

from src.analytics.demand_forecast import DemandForecast, Method
from src.analytics.production_plan import (
    Adjustment,
    PlanningInputs,
    ProductionPlan,
    build_production_plan,
)
from src.reports.demand_forecast import ForecastToolResult
from src.reports.owners.base import Contract
from src.storage.sqlite import SQLiteDatabase


class SavedPlan(Contract):
    plan: ProductionPlan
    parent_id: str | None
    created_at: AwareDatetime
    approved_at: AwareDatetime | None


class ProductionPlanStore:
    def __init__(self, database: SQLiteDatabase, owner_id: str):
        self.database = database
        self.owner_id = owner_id

    @staticmethod
    async def _schema(conn):
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS production_plans (
                owner_id TEXT NOT NULL, id TEXT NOT NULL, parent_id TEXT,
                created_at TEXT NOT NULL, approved_at TEXT,
                forecast TEXT NOT NULL, inputs TEXT NOT NULL, body TEXT NOT NULL,
                PRIMARY KEY(owner_id, id),
                FOREIGN KEY(owner_id, parent_id) REFERENCES production_plans(owner_id, id)
            )
        """)

    @staticmethod
    def _plan(row):
        return SavedPlan(
            plan=ProductionPlan.model_validate_json(row["body"]),
            parent_id=row["parent_id"],
            created_at=row["created_at"],
            approved_at=row["approved_at"],
        )

    async def _read(self, conn, id_):
        async with conn.execute(
            "SELECT * FROM production_plans WHERE owner_id=? AND id=?",
            (self.owner_id, id_),
        ) as cursor:
            return await cursor.fetchone()

    async def get(self, id_: str) -> SavedPlan | None:
        async with self.database.connect() as conn:
            await self._schema(conn)
            row = await self._read(conn, id_)
        return self._plan(row) if row else None

    async def recent(self) -> list[SavedPlan]:
        async with self.database.connect() as conn:
            await self._schema(conn)
            async with conn.execute(
                "SELECT id, parent_id, created_at, approved_at, body FROM production_plans WHERE owner_id=? ORDER BY created_at DESC LIMIT 20",
                (self.owner_id,),
            ) as cursor:
                return [self._plan(row) for row in await cursor.fetchall()]

    async def create(
        self, forecast: DemandForecast, inputs: PlanningInputs, method: Method
    ) -> SavedPlan:
        async with self.database.connect() as conn:
            await self._schema(conn)
            return await self._save(conn, forecast, inputs, method, None, ())

    async def _save(self, conn, forecast, inputs, method, parent_id, adjustments):
        plan = build_production_plan(forecast, inputs, method, adjustments=adjustments)
        if parent_id is not None:
            plan = plan.model_copy(
                update={
                    "id": hashlib.sha256(f"{parent_id}/{plan.id}".encode()).hexdigest()
                }
            )
        await conn.execute(
            """INSERT OR IGNORE INTO production_plans
            (owner_id,id,parent_id,created_at,forecast,inputs,body) VALUES(?,?,?,?,?,?,?)""",
            (
                self.owner_id,
                plan.id,
                parent_id,
                datetime.now(UTC).isoformat(),
                forecast.model_dump_json(),
                inputs.model_dump_json(),
                plan.model_dump_json(),
            ),
        )
        await conn.commit()
        return self._plan(await self._read(conn, plan.id))

    async def revise(self, id_: str, change: Adjustment) -> SavedPlan:
        async with self.database.connect() as conn:
            await self._schema(conn)
            row = await self._read(conn, id_)
            if row is None:
                raise ValueError("План недоступен")
            original = self._plan(row).plan
            previous = tuple(
                a
                for a in original.adjustments
                if (a.key, a.week) != (change.key, change.week)
            )
            if change.demand_delta != 0:
                previous = (*previous, change)
            revised = tuple(sorted(previous, key=lambda a: (a.week, a.key)))
            if original.adjustments == revised:
                return self._plan(row)
            return await self._save(
                conn,
                DemandForecast.model_validate_json(row["forecast"]),
                PlanningInputs.model_validate_json(row["inputs"]),
                original.method,
                id_,
                revised,
            )

    async def approve(self, id_: str) -> SavedPlan:
        async with self.database.connect() as conn:
            await self._schema(conn)
            await conn.execute(
                "UPDATE production_plans SET approved_at=COALESCE(approved_at,?) WHERE owner_id=? AND id=?",
                (datetime.now(UTC).isoformat(), self.owner_id, id_),
            )
            await conn.commit()
            row = await self._read(conn, id_)
        if row is None:
            raise ValueError("План недоступен")
        return self._plan(row)


def is_plan_request(text: str) -> bool:
    return bool(
        re.search(
            r"\b(?:план\w*|прогноз\w*|потребност\w*|дефицит\w*|сколько)\b", text, re.I
        )
        and re.search(r"производств|выпуск|закуп|сырь|материал", text, re.I)
    )


def summarize_plan(saved: SavedPlan, sku: str | None = None) -> ForecastToolResult:
    plan = saved.plan
    title = "План подтверждён локально" if saved.approved_at else "Проект плана"
    lines = [f"**{title}** `{plan.id}`. Остатки на {plan.stock_at:%d.%m.%Y}."]
    rows = [r for r in plan.rows if sku is None or r.key == sku]
    if not rows:
        return ForecastToolResult(text="В плане нет выбранного SKU.", fact_count=0)
    if sku is None:
        rows.sort(key=lambda r: (r.quantity == 0, r.week, r.key))
    count = 0
    for row in rows[:20]:
        item = plan.items[row.key]
        action = "к выпуску" if row.role == "manufacture" else "к заказу"
        value = (
            f"{action} {row.quantity:f} {escape(item.unit)}"
            if row.quantity is not None
            else f"{action} нет расчёта"
        )
        order = f", заказать к {row.order_by:%d.%m.%Y}" if row.order_by else ""
        problems = f". {escape('; '.join(row.issues))}" if row.issues else ""
        lines.append(
            f"- {row.week:%d.%m.%Y} · {escape(item.label)} · {value}{order}{problems}"
        )
        count += row.quantity is not None
    if len(rows) > 20:
        lines.append("Для детализации укажите SKU.")
    return ForecastToolResult(text="\n\n".join(lines), fact_count=count)
