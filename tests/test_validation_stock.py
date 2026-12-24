from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

import pytest

from src.integrations.onec import odata_planning as api
from src.validation.stock import balances


@pytest.mark.anyio
async def test_history_stock_positive_protection_and_units():
    item = SimpleNamespace(id=UUID(int=1))
    row = {
        "Номенклатура_Key": str(item.id),
        "Характеристика_Key": str(UUID(int=0)),
        "Организация_Key": str(UUID(int=2)),
        "СтруктурнаяЕдиница_Key": str(UUID(int=3)),
        "Склад_Key": str(UUID(int=3)),
        "ТипДвижения": "Отгрузка",
    }

    class Reader:
        async def balances(self, register, keys, day):
            assert keys == {item.id}
            if register == api.STOCK:
                return [{**row, api.AMOUNT: 10}]
            return [{**row, api.AMOUNT: n} for n in (2, -3)] + [
                {**row, "ТипДвижения": "Иное", api.AMOUNT: 6}
            ]

    key = api._sku(row)
    data = (await balances(Reader(), {key: item}, None))[key]
    assert (
        data["physical"] == 10
        and data["protected"] == Decimal("2")
        and data["location_coverage"]
    )
