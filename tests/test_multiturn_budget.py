import sqlite3

import pytest

from src.agent.budget import MULTITURN_LIMIT, RESERVE, Budget, BudgetExceeded


def test_multiturn_reservations_are_shared_and_atomic(tmp_path):
    path = tmp_path / "ledger"
    first = Budget(path, "mt-first")
    other = Budget(path, "mt-second")
    ident = first.reserve()
    with pytest.raises(BudgetExceeded):
        other.reserve()
    with sqlite3.connect(path) as db:
        db.execute("UPDATE calls SET charge=1, state='unknown' WHERE id=?", (ident,))
    with pytest.raises(BudgetExceeded):
        other.reserve()
    with sqlite3.connect(path) as db:
        db.execute(
            "UPDATE calls SET charge=?, state='counted'",
            (MULTITURN_LIMIT - RESERVE + 1,),
        )
    with pytest.raises(BudgetExceeded):
        other.reserve()
    with sqlite3.connect(path) as db:
        db.execute("UPDATE calls SET charge=charge-1")
    assert other.reserve() > ident
