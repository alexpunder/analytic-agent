"""Mock-каналы со снимком входов и результатов; нет запросов к рабочей УНФ."""

from datetime import date, datetime
from uuid import uuid4

from src.analytics.onec_production import (
    ProductionLine,
    ProductionPolicy,
    ProductionSource,
    calculate_production,
)
from src.analytics.onec_shipments import (
    ChannelResult,
    ShipmentLine,
    ShipmentPolicy,
    ShipmentSource,
    calculate_shipments,
)
from src.analytics.wb_weekly import MOSCOW, iso_week_period
from src.integrations.onec.config import OneCSettings
from src.integrations.onec.store import OneCStore


class ChannelService:
    def __init__(self, settings: OneCSettings, owner_id: str):
        self.settings = settings
        self.store = OneCStore(
            settings.database_path, owner_id, settings.database_id, settings.mode
        )

    async def save(self, result: ChannelResult, inputs: dict) -> None:
        """Сохранить новый неизменяемый scoped mock-снимок и входы, без API/LLM."""
        if (result.owner_id, result.database_id, result.mode) != self.store.scope:
            raise ValueError("Область результата не совпадает")
        import json

        async with self.store.connect() as db:
            await db.execute("""CREATE TABLE IF NOT EXISTS onec_channel_snapshots (
                id TEXT PRIMARY KEY, owner_id TEXT, database_id TEXT, mode TEXT, body TEXT, inputs TEXT)""")
            await db.execute(
                "INSERT INTO onec_channel_snapshots VALUES (?, ?, ?, ?, ?, ?)",
                (
                    result.snapshot_id,
                    *self.store.scope,
                    result.model_dump_json(),
                    json.dumps(inputs, ensure_ascii=False),
                ),
            )
            await db.commit()

    async def get(self, snapshot_id: str) -> ChannelResult | None:
        """Читать свой готовый снимок без повторного сбора; чужой ID возвращает None."""
        async with self.store.connect() as db:
            async with db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='onec_channel_snapshots' AND type='table'"
            ) as cursor:
                if await cursor.fetchone() is None:
                    return None
            async with db.execute(
                "SELECT body FROM onec_channel_snapshots WHERE id=? AND owner_id=? AND database_id=? AND mode=?",
                (snapshot_id, *self.store.scope),
            ) as cursor:
                row = await cursor.fetchone()
        return ChannelResult.model_validate_json(row[0]) if row else None

    async def get_inputs(
        self, snapshot_id: str
    ) -> (
        tuple[ShipmentSource, ShipmentPolicy]
        | tuple[ProductionSource, ProductionPolicy]
        | None
    ):
        """Прочитать полные нормализованные входы своего снимка, без top-N и сети.

        Args:
            snapshot_id: ID ранее сохранённого ChannelResult своей базы/владельца.

        Returns:
            Проверенные source/policy отгрузок либо выпуска. Неизвестный/чужой ID
            возвращает None. Это синтетические входы, не структура рабочей УНФ.
            Повторного сбора и новых записей нет; повреждённый JSON/контракт — ошибка.
        """
        import json

        if await self.get(snapshot_id) is None:
            return None
        async with self.store.connect() as db:
            async with db.execute(
                "SELECT body, inputs FROM onec_channel_snapshots WHERE id=? AND owner_id=? AND database_id=? AND mode=?",
                (snapshot_id, *self.store.scope),
            ) as cursor:
                row = await cursor.fetchone()
        if row is None:
            return None
        result = ChannelResult.model_validate_json(row[0])
        if (result.owner_id, result.database_id, result.mode) != self.store.scope:
            raise ValueError("Метаданные снимка вне scope")
        inputs = json.loads(row[1])
        if result.channel == "production":
            source = ProductionSource.model_validate(inputs["source"])
            if source.source_id != result.source_id or source.period != result.period:
                raise ValueError("Входы выпуска не соответствуют снимку")
            return source, ProductionPolicy.model_validate(inputs["policy"])
        source = ShipmentSource.model_validate(inputs["source"])
        if (source.owner_id, source.database_id, source.mode) != self.store.scope:
            raise ValueError("Входы снимка вне scope")
        if source.source_id != result.source_id or source.period != result.period:
            raise ValueError("Входы отгрузок не соответствуют снимку")
        return source, ShipmentPolicy.model_validate(inputs["policy"])

    async def collect(self, channel: str, week: date) -> ChannelResult:
        """Создать ограниченную demo-отгрузку и сохранить входы/готовые KPI.

        channel=online/wholesale/golden_apple/production, week — закрытая неделя
        Москвы; покрытие 2026-11-30. Выпуск не включает табель и ставки.
        Вне покрытия unavailable. При выключенном сборе/live/неизвестном канале
        ValueError. Это синтетический сценарий, не дополнительный REST-метод.
        """
        if (
            not self.settings.enabled
            or self.settings.mode != "mock"
            or channel not in {"online", "wholesale", "golden_apple", "production"}
        ):
            raise ValueError("Канал доступен только в явно включённом mock")
        today = datetime.now(MOSCOW).date()
        period = iso_week_period(week, as_of=today)
        if channel == "production":
            return await self._production(week, period, today)
        source = ShipmentSource(
            source_id=str(uuid4()),
            owner_id=self.store.scope[0],
            database_id=self.settings.database_id,
            retrieved_at=datetime.now(MOSCOW),
            period=period,
            status="complete" if week == date(2026, 11, 30) else "unavailable",
            lines=tuple(
                ShipmentLine(
                    line_id=f"line-{idx}",
                    document_id="shipment-a" if idx < 2 else "return-b",
                    organization_id="org-demo",
                    buyer_id="online-demo",
                    product_id=f"sku-{idx}",
                    occurred_at=f"{week}T12:00:00+03:00",
                    operation="shipment" if idx < 2 else "return",
                    category="goods",
                    amount_after_discount=amount,
                    quantity="1",
                )
                for idx, amount in enumerate(("1000", "500", "100"))
            )
            if week == date(2026, 11, 30)
            else (),
        )
        policy = ShipmentPolicy(
            organization_ids=("org-demo",), buyer_ids=("online-demo",)
        )
        if channel != "online":
            buyers = tuple(f"client-{i}" for i in range(6))
            policy = ShipmentPolicy(
                organization_ids=("org-b2b",),
                buyer_ids=("golden-apple-demo",)
                if channel == "golden_apple"
                else buyers,
                excluded_buyer_ids=("intragroup-demo", "wb-demo", "online-demo")
                + (("golden-apple-demo",) if channel == "wholesale" else ()),
            )
            records = [
                (buyer, str((i + 1) * 100)) for i, buyer in enumerate(buyers)
            ] + [
                ("golden-apple-demo", "2000"),
                ("intragroup-demo", "99999"),
                ("wb-demo", "88888"),
                ("online-demo", "77777"),
            ]
            source = source.model_copy(
                update={
                    "lines": tuple(
                        ShipmentLine(
                            line_id=f"b2b-line-{i}",
                            document_id=f"shipment-{i}",
                            organization_id="org-b2b",
                            buyer_id=buyer,
                            product_id=f"sku-{i}",
                            occurred_at=f"{week}T12:00:00+03:00",
                            operation="shipment",
                            category="goods",
                            amount_after_discount=amount,
                            quantity="1",
                        )
                        for i, (buyer, amount) in enumerate(records)
                    )
                    if source.status == "complete"
                    else ()
                }
            )
        data = calculate_shipments(source, policy, week, as_of=today)
        result = ChannelResult(
            snapshot_id=str(uuid4()),
            source_id=source.source_id,
            owner_id=source.owner_id,
            database_id=source.database_id,
            channel=channel,
            period=period,
            retrieved_at=source.retrieved_at,
            status=data["status"],
            metrics=data["metrics"],
            units={
                "revenue": "RUB",
                "shipment_documents": "documents",
                "average_shipment": "RUB/document",
                "units": "units",
                "cost": "RUB",
                "profit": "RUB",
                "unique_clients": "clients",
                "revenue_per_client": "RUB/client",
                "top5_share": "%",
            },
            products=dict(
                sorted(data["products"].items(), key=lambda p: (-p[1], p[0]))[:5]
            ),
            customers=dict(
                sorted(data["customers"].items(), key=lambda p: (-p[1], p[0]))[:5]
            ),
            truncated=len(data["products"]) > 5 or len(data["customers"]) > 5,
            warnings=(
                *data["warnings"],
                "Синтетика. Нет реального профиля, себестоимости и прибыли.",
            ),
        )
        await self.save(
            result,
            {
                "source": source.model_dump(mode="json"),
                "policy": policy.model_dump(mode="json"),
            },
        )
        return result

    async def _production(self, week, period, today) -> ChannelResult:
        source = ProductionSource(
            source_id=str(uuid4()),
            period=period,
            status="complete" if week == date(2026, 11, 30) else "unavailable",
            lines=tuple(
                ProductionLine(
                    line_id=f"line-{i}",
                    document_id="output-demo",
                    product_id=sku,
                    occurred_at=f"{week}T12:00:00+03:00",
                    quantity=amount,
                )
                for i, (sku, amount) in enumerate(
                    (
                        ("candle-demo", "100"),
                        ("diffuser-demo", "50"),
                        ("gshb-demo", "25"),
                        ("semifinished-demo", "999"),
                    )
                )
            )
            if week == date(2026, 11, 30)
            else (),
        )
        policy = ProductionPolicy(
            product_areas={
                "candle-demo": "candles",
                "diffuser-demo": "diffusers",
                "gshb-demo": "gshb",
            },
            excluded_product_ids=("semifinished-demo",),
        )
        data = calculate_production(source, policy, week, as_of=today)
        result = ChannelResult(
            snapshot_id=str(uuid4()),
            source_id=source.source_id,
            owner_id=self.store.scope[0],
            database_id=self.settings.database_id,
            channel="production",
            methodology_version="onec-production-demo-v1",
            period=period,
            retrieved_at=datetime.now(MOSCOW),
            status=data["status"],
            metrics=data["metrics"],
            products={},
            areas=data["areas"],
            units={
                "output_units": "units",
                "hours": "hours",
                "productivity": "units/hour",
                "estimated_labor": "RUB",
            },
            warnings=(
                *data["warnings"],
                "Синтетический выпуск, не данные УНФ компании.",
            ),
        )
        await self.save(
            result,
            {
                "source": source.model_dump(mode="json"),
                "policy": policy.model_dump(mode="json"),
            },
        )
        return result
