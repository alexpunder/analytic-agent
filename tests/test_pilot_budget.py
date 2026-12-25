import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from src.agent.budget import (
    LIMIT,
    PILOT_LIMIT,
    RESERVE,
    Budget,
    BudgetExceeded,
    evaluation,
)


def test_pilot_separate_and_strict(tmp_path):
    p = tmp_path / "ledger"
    with pytest.raises(BudgetExceeded), evaluation(p, "pilot09-no-ledger"):
        pass
    regular = Budget(p, "earlier")
    regular.reserve()
    with sqlite3.connect(p) as db:
        db.execute("UPDATE calls SET charge=?,state='counted'", (LIMIT,))

    def attempt(n):
        try:
            return Budget(p, f"pilot09-case-{n}").reserve()
        except BudgetExceeded:
            return None

    with ThreadPoolExecutor(5) as pool:
        ids = [i for i in pool.map(attempt, range(8)) if i]
    assert len(ids) == 1
    with sqlite3.connect(p) as db:
        db.execute("UPDATE calls SET state='unknown',charge=1 WHERE id=?", ids)
    assert not attempt("restart")
    with sqlite3.connect(p) as db:
        db.execute(
            "UPDATE calls SET state='counted',charge=? WHERE id=?",
            (PILOT_LIMIT - RESERVE + 1, *ids),
        )
    assert not attempt("msi")
    with sqlite3.connect(p) as db:
        db.execute("UPDATE calls SET charge=charge-1 WHERE id=?", ids)
    assert attempt("msi")
    with pytest.raises(BudgetExceeded):
        regular.reserve()


@pytest.mark.anyio
async def test_real_provider_hooks_without_network(tmp_path):
    import httpx2

    from src.agent.yandex import YandexSettings, yandex_provider

    p = tmp_path / "ledger"
    Budget(p, "old")

    async def response(req):
        assert req.headers["x-data-logging-enabled"] == "false"
        return httpx2.Response(
            200,
            json={
                "usage": {
                    "prompt_tokens": 70,
                    "completion_tokens": 9,
                    "total_tokens": 79,
                },
                "choices": [],
            },
        )

    with evaluation(p, "pilot09-sample") as journal:
        provider, model = yandex_provider(
            YandexSettings(api_key="demo", folder_id="a" * 20),
            transport=httpx2.MockTransport(response),
        )
        async with provider.client as client:
            await client.chat.completions.create(
                model=model,
                store=False,
                max_completion_tokens=50,
                messages=[{"role": "user", "content": "Проверка"}],
            )
        assert journal.totals()[0][-1] == 97
