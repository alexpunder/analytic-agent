from datetime import date
from decimal import Decimal
from types import SimpleNamespace as Record

import pytest

from scripts.agent_field import pdf_valid
from scripts.agent_field_cases import Case, cases
from scripts.agent_field_score import contains, grade, normalize, route
from src.validation.archive import PERIODS


def test_field_protocol():
    item = Record(
        article="item-12",
        key="item-1",
        group="flowers",
        revenue=Decimal("100.05"),
        units=3,
        daily={1: 1, 2: 2},
    )
    plan = list(cases(item, item))
    seen = set()
    for case in plan:
        assert case.key not in seen
        assert isinstance(case.expect, tuple)
        assert not case.parent or case.parent in seen
        seen.add(case.key)
    assert len(seen) == 86
    assert {case.period for case in plan} == set(PERIODS)
    assert {case.forecast[2] for case in plan if case.forecast} == {1, 4, 8, 13, 26}
    assert {case.forecast[1] for case in plan if case.forecast} == {
        "product",
        "group",
        "channel",
    }


@pytest.mark.parametrize(
    ("answer", "value", "expected"),
    [
        ("Осталось 2\u202f134,68 ₽", "2134.675", True),
        ("−16,00 ₽", "16", False),
        ("−16,00 ₽", "-16", True),
        ("1 234,50 ₽", "234.5", False),
        ("11.12.2026", "11.12", False),
        ("—", "0", False),
        ("0 ₽", None, False),
    ],
)
def test_exact_amount(answer, value, expected):
    assert contains(normalize(answer), value) is expected


def test_routes_with_alternatives_and_required_tools():
    assert route("a|b+c", ["c", "b"])
    assert not route("a|b+c", ["b"])
    assert not route("a|b+c", ["a", "c"])
    assert route("-", [])
    assert not route("card", ["create_owner_report"])


@pytest.mark.anyio
async def test_stale_answer_with_right_number_does_not_pass(tmp_path):
    case = Case("M01", "показатель", "get_owner_report", numbers=(3,))
    ans = Record(content="3 шт.", failed=False, owner_report_id="old")
    row = {"tools": ["get_owner_report"], "evidence": 0}
    checks = await grade(case, ans, row, None, Record(id="new"), None, None, tmp_path)
    assert checks["value0"] and not checks["version"] and not checks["facts"]


def test_document_must_match_period_revision_and_be_complete(tmp_path):
    span = Record(start=date(2026, 1, 1), end=date(2026, 1, 31))
    report = Record(context=Record(periods=Record(current=span)), revision=1)
    answer = Record(document_name="Сводка_2026-01-01_2026-01-31_v1.pdf")
    path = tmp_path / "data/reports/key" / answer.document_name
    path.parent.mkdir(parents=True)
    path.write_bytes(b"%PDF-")
    assert not pdf_valid(tmp_path, answer, report)
    path.write_bytes(b"%PDF-1.6\n%%EOF")
    assert pdf_valid(tmp_path, answer, report)
    report.revision = 2
    assert not pdf_valid(tmp_path, answer, report)
