import asyncio
import json
from concurrent.futures import ThreadPoolExecutor

import httpx2
import pytest

from src.agent.budget import LIMIT, RESERVE, Budget, BudgetExceeded


def test_concurrent_restart(tmp_path):
    p = tmp_path / "budget"
    b = Budget(p, "t")

    def reserve(_):
        try:
            return b.reserve()
        except BudgetExceeded:
            return None

    with ThreadPoolExecutor(8) as pool:
        assert sum(bool(x) for x in pool.map(reserve, range(9))) == LIMIT // RESERVE
    with pytest.raises(BudgetExceeded):
        Budget(p, "next").reserve()


@pytest.mark.parametrize(
    "usage,cost",
    [
        ({"prompt_tokens": 27, "completion_tokens": 3}, 36),
        ({}, RESERVE),
        ({"prompt_tokens": 0, "completion_tokens": 0}, RESERVE),
    ],
)
def test_reservations(tmp_path, usage, cost):
    b = Budget(tmp_path / "budget", "t")

    async def check():
        async with httpx2.AsyncClient(
            transport=httpx2.MockTransport(
                lambda req: httpx2.Response(200, json={"usage": usage})
            ),
            event_hooks={"request": [b.before], "response": [b.after]},
        ) as client:
            payload = {"model": "test/qwen4-35b-a3b", "store": False, "max_tokens": 20}
            await client.post("https://test.invalid", json=payload)
            with pytest.raises(BudgetExceeded):
                await client.post(
                    "https://test.invalid",
                    content=json.dumps(payload | {"max_tokens": 4096}),
                )

    asyncio.run(check())
    assert b.totals()[0][-1] == cost
