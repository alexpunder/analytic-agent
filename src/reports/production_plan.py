"""Локальные версии плана и подтверждение пользователем."""

import hashlib
import re
from datetime import UTC, datetime, timedelta
from html import escape
from itertools import islice

from pydantic import AwareDatetime

from src.analytics.demand_forecast import DemandForecast, Method
from src.analytics.demand_history import WEEK
from src.analytics.production_evidence import REVIEW_VERSION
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
    review_note: str | None = None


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
        await conn.execute("""CREATE TABLE IF NOT EXISTS production_plan_review (
            owner_id TEXT NOT NULL, plan_id TEXT NOT NULL, note TEXT NOT NULL,
            PRIMARY KEY(owner_id,plan_id), FOREIGN KEY(owner_id,plan_id) REFERENCES production_plans(owner_id,id)
        )""")

    @staticmethod
    def _plan(row):
        return SavedPlan(
            plan=ProductionPlan.model_validate_json(row["body"]),
            parent_id=row["parent_id"],
            created_at=row["created_at"],
            approved_at=row["approved_at"],
            review_note=row["review_note"],
        )

    async def _read(self, conn, id_):
        async with conn.execute(
            """SELECT p.*, r.note AS review_note FROM production_plans p
               LEFT JOIN production_plan_review r ON r.owner_id=p.owner_id AND r.plan_id=p.id
               WHERE p.owner_id=? AND p.id=?""",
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
                """SELECT p.id,p.parent_id,p.created_at,p.approved_at,p.body,r.note AS review_note FROM production_plans p
                   LEFT JOIN production_plan_review r ON r.owner_id=p.owner_id AND r.plan_id=p.id
                   WHERE p.owner_id=? ORDER BY p.created_at DESC LIMIT 20""",
                (self.owner_id,),
            ) as cursor:
                return [self._plan(row) for row in await cursor.fetchall()]

    async def create(
        self,
        forecast: DemandForecast,
        inputs: PlanningInputs,
        method: Method,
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

    async def approve(self, id_: str, note: str | None = None) -> SavedPlan:
        async with self.database.connect() as conn:
            await self._schema(conn)
            await conn.execute("BEGIN IMMEDIATE")
            row = await self._read(conn, id_)
            if row is None:
                raise ValueError("План недоступен")
            current = self._plan(row)
            if current.approved_at is not None:
                await conn.commit()
                return current
            if current.plan.source_mode == "observed" and (
                (current.plan.control and current.plan.control.state == "mismatch")
                or any(row.quantity is None for row in current.plan.rows)
            ):
                raise ValueError(
                    "Устраните расхождение сверки или неполный расчёт перед подтверждением"
                )
            if (
                current.plan.source_mode == "observed"
                and review_flags(current.plan)
                and not (note or "").strip()
            ):
                raise ValueError(
                    "Опишите решение по предупреждениям перед локальным подтверждением"
                )
            if note and len(note.strip()) > 500:
                raise ValueError("Комментарий должен занимать не более 500 знаков")
            await conn.execute(
                "UPDATE production_plans SET approved_at=COALESCE(approved_at,?) WHERE owner_id=? AND id=?",
                (datetime.now(UTC).isoformat(), self.owner_id, id_),
            )
            if note and note.strip():
                await conn.execute(
                    "INSERT INTO production_plan_review(owner_id,plan_id,note) VALUES(?,?,?)",
                    (self.owner_id, id_, note.strip()),
                )
            await conn.commit()
            row = await self._read(conn, id_)
        if row is None:
            raise ValueError("План недоступен")
        return self._plan(row)


def review_flags(plan):
    flags = []
    if not plan.review_version or not plan.source_audits:
        flags.append("Нет журнала рабочих чтений для этой версии")
    elif plan.review_version != REVIEW_VERSION:
        flags.append("Проверка сроков сохранена по прежней версии правил")
    if not plan.control or plan.control.state != "matched":
        flags.append("Фактический выпуск не подтверждён сверкой с регистром")
    if any(
        row.timing
        and row.timing.state
        in {"late", "uncovered", "needs_transfer", "unverified", "same_day_unverified"}
        for row in plan.rows
    ):
        flags.append(
            "Есть ранний дефицит, потребность в перемещении или непроверенный срок"
        )
    if plan.target is None:
        flags.append(
            "Контрольный склад выпуска не задан, сроки проверены по общему пулу"
        )
    if any(row.quantity is None for row in plan.rows):
        flags.append("Для части позиций объём не рассчитан")
    if any(row.adjustment is not None for row in plan.rows):
        flags.append("Спрос скорректирован вручную")
    return tuple(flags)


def summarize_validation(saved):
    plan = saved.plan
    lines = [
        f"**Проверка плана** `{plan.id}`. Версия источника `{plan.source_revision}`."
    ]
    from src.reports.historical_evidence import plan_evidence

    if details := plan_evidence(plan):
        lines.append(details)
    if plan.control:
        control = plan.control
        states = {
            "matched": "совпало",
            "mismatch": "расхождение",
            "no_activity": "выпуск не найден",
            "unavailable": "сверка недоступна",
        }
        lines.append(
            f"Выпуск за неделю с {control.week:%d.%m.%Y}: {states[control.state]}. Документов {control.documents}, позиций движений {control.item_movements}, расхождений {control.mismatches}."
        )
    if plan.source_audits:
        lines.append(f"Проверено проекций источника: {len(plan.source_audits)}.")
    lines.extend(f"- {flag}" for flag in review_flags(plan))
    return ForecastToolResult(
        text="\n\n".join(lines),
        fact_count=int(bool(plan.source_audits or plan.control)),
        plan_id=plan.id,
    )


def summarize_line(saved, sku, week):
    plan = saved.plan
    row = next((r for r in plan.rows if r.key == sku and r.week == week), None)
    if row is None:
        return ForecastToolResult(
            text="В выбранной версии нет строки с этим SKU и неделей.", fact_count=0
        )
    item = plan.items[sku]
    balance = plan.stock.get(sku)

    def show(value):
        return f"{value:f}" if value is not None else "нет подтверждённой величины"

    lines = [
        f"**{escape(item.label)}** (`{sku}`) · {week:%d.%m.%Y} · план `{plan.id}`."
    ]
    lines.append(
        f"Потребность {show(row.demand)} {escape(item.unit)}. Условный остаток к началу {show(row.opening)}. Приход за неделю {show(row.receipts)}. Недельный дефицит {show(row.shortage)}. Расчётное количество {show(row.quantity)}."
    )
    if timing := row.timing:
        lines.append(
            f"Подтверждённый запас к началу недели {show(timing.firm_opening)}. Приход назначен на понедельник без точного времени: {show(timing.arrivals_by_need)}. Позже на неделе: {show(timing.arrivals_later)}. Ранний дефицит {show(timing.early_gap)}. Дефицит на указанном складе {show(timing.target_gap)}."
        )
    if balance:
        lines.append(
            f"Исходный физический остаток {show(balance.physical)}, защищено {show(balance.protected)}. Складских разрезов {len(balance.locations)}."
        )
        for loc in balance.locations[:10]:
            lines.append(
                f"- Организация `{loc.organization}`, склад {escape(loc.warehouse_label) if loc.warehouse_label else f'`{loc.warehouse}`'}. Физически {show(loc.physical)}, защищено {show(loc.protected)}."
            )
        for receipt in [
            entry for entry in balance.receipts if week <= entry.due < week + WEEK
        ][:10]:
            location = (
                f" · склад `{receipt.location.warehouse}`" if receipt.location else ""
            )
            lines.append(
                f"- Зачтён заказ `{receipt.order_id or receipt.id}`: {show(receipt.quantity)} к {receipt.due:%d.%m.%Y}{location}."
            )
        for receipt in balance.excluded_receipts[:10]:
            lines.append(
                f"- Исключён заказ `{receipt.id}`: {show(receipt.quantity)}. {escape(receipt.reason)}."
            )
    for requirement in row.requirements[:10]:
        lines.append(
            f"- Изделие **{escape(plan.items[requirement.parent].label)}** требует {show(requirement.quantity)}. Спецификация `{requirement.recipe_id}`."
        )
    lines.extend(row.issues)
    return ForecastToolResult(
        text="\n\n".join(lines),
        fact_count=int(row.quantity is not None),
        plan_id=plan.id,
    )


def is_plan_request(text: str) -> bool:
    return bool(
        re.search(
            r"\b(?:план\w*|прогноз\w*|потребност\w*|дефицит\w*|сколько|что|почему|провер\w*|обосн\w*)\b",
            text,
            re.I,
        )
        and re.search(
            r"производств|выпуск|закуп|сырь|материал|купить|заказать\s+у\s+постав",
            text,
            re.I,
        )
    )


def summarize_plan(saved: SavedPlan, sku: str | None = None) -> ForecastToolResult:
    plan = saved.plan
    title = "План подтверждён локально" if saved.approved_at else "Проект плана"
    lines = [f"**{title}** `{plan.id}`. Остатки на {plan.stock_at:%d.%m.%Y}."]
    flags = review_flags(plan)
    if flags:
        lines.append(
            f"Перед использованием проверьте {len(flags)} предупреждений. Количества ниже являются расчётным сценарием."
        )
    rows = [r for r in plan.rows if sku is None or r.key == sku]
    if not rows:
        return ForecastToolResult(text="В плане нет выбранного SKU.", fact_count=0)
    if sku is None:
        rows.sort(key=lambda r: (r.quantity == 0, r.week, r.key))
    count = 0
    for row in rows[:20]:
        item = plan.items[row.key]
        action = "расчёт выпуска" if row.role == "manufacture" else "расчёт закупки"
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
    return ForecastToolResult(
        text="\n\n".join(lines), fact_count=count, plan_id=plan.id
    )


def material_balance(plan, row):
    """Показать исходные поля недели, не вычитая уже учтённые поступления повторно."""
    item = plan.items[row.key]

    def qty(value):
        return "нет данных" if value is None else f"{value:f} {escape(item.unit)}"

    sources = ", ".join(
        f"{escape(plan.items[x.parent].label)} ({qty(x.quantity)})"
        for x in row.requirements[:5]
    )
    text = (
        f"{row.week:%d.%m.%Y} · {escape(item.label)} · валовая потребность {qty(row.demand)}. "
        f"Расчётный остаток на начало {qty(row.opening)}, поступления {qty(row.receipts)}, "
        f"дефицит {qty(row.shortage)}, к закупке с учётом партии {qty(row.quantity)}."
    )
    if sources:
        text += " На выпуск — " + sources + "."
        if len(row.requirements) > 5:
            text += " Показаны первые пять изделий."
    if row.order_by:
        text += f" Заказать к {row.order_by:%d.%m.%Y}."
    if row.timing and row.timing.early_gap:
        text += " Ранний дефицит " + qty(row.timing.early_gap) + "."
    if row.issues:
        text += " " + escape("; ".join(row.issues))
    return text


def material_totals(plan, question=""):
    """Итоги строк закупки за горизонт. Единицы и варианты сырья не объединяются."""
    duration = re.findall(
        r"срок\w* поставк\w*\s*(\d{1,3})\s*(нед|дн|день)", question.casefold()
    )
    rows = {}
    for row in plan.rows:
        if row.role == "purchase":
            rows.setdefault(row.key, []).append(row)
    for key, batch in rows.items():
        item = plan.items[key]

        def amount(field, batch=batch, item=item):
            values = [getattr(r, field) for r in batch]
            if None in values:
                return "нет данных"
            value = format(sum(values), "f")
            if "." in value:
                value = value.rstrip("0").rstrip(".")
            return f"{value} {escape(item.unit)}"

        timing = ""
        if len(duration) == 1 and all(r.quantity is not None for r in batch):
            count, unit = duration[0]
            days = int(count) * (7 if unit == "нед" else 1)
            first = min((r.week for r in batch if r.quantity > 0), default=None)
            if first and 0 < days <= 365:
                timing = f" При условном сроке поставки {days} дн. первая закупка нужна к {first:%d.%m.%Y}, расчётная дата заказа не позднее {first - timedelta(days=days):%d.%m.%Y}. Проверьте, не истёк ли срок."
        yield f"Материал · {escape(item.label[:120])} · за весь план по рассчитанным строкам потребность {amount('demand')}, к закупке {amount('quantity')}.{timing}"


def summarize_materials(saved, sku=None, week=None, position=None):
    """Баланс конкретной версии, с устойчивой нумерацией материалов и уточнением недели."""
    plan = saved.plan
    purchases = sorted(
        (r for r in plan.rows if r.role == "purchase"), key=lambda r: (r.week, r.key)
    )
    keys = sorted({r.key for r in purchases})

    def missing(reason):
        return ForecastToolResult(text=reason, plan_id=plan.id, fact_count=0)

    if position is not None:
        if not 1 <= position <= len(keys) or sku and sku != keys[position - 1]:
            return missing("Уточните один номер материала в этом плане.")
        sku = keys[position - 1]
    matches = [
        r
        for r in purchases
        if (not sku or r.key == sku) and (not week or r.week == week)
    ]
    if not matches:
        return missing("В плане нет таких строк сырья. Уточните материал и неделю.")
    lines = [
        "**Сырьё по плану**. Потребность указана до зачёта запасов. Объём закупки — расчёт, требуется проверка сроков.",
        *review_flags(plan),
    ]
    if not sku and not week:
        lines.extend(islice(material_totals(plan), 5))
    numbers = {k: n for n, k in enumerate(keys, 1)}
    for r in matches[:30]:
        lines.append(f"- Материал №{numbers[r.key]} · " + material_balance(plan, r))
    if len(matches) > 30:
        lines.append(
            f"Показано 30 из {len(matches)} строк. Назовите номер материала или дату понедельника. Материалов в плане {len(keys)}."
        )
    return ForecastToolResult(
        text="\n\n".join(lines), plan_id=plan.id, fact_count=len(matches[:30])
    )
