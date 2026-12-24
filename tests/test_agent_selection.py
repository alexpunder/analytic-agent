import pytest

from src.chat.intents import PeriodIssue, understand
from src.chat.messages import Message
from src.chat.selection import bind


def test_persistent_references_ignore_failures():
    m = Message(
        role="assistant",
        owner_report_id="v1",
        selection={
            "catalog": "c1",
            "channel": "wb",
            "rows": [
                {"uid": str(n), "article": f"A{n}", "channel": "wb"} for n in range(3)
            ],
        },
    )
    messages = [m.saved(), *([{"failed": True, "owner_report_id": "v2"}] * 5)]

    def read(q, ident="v1"):
        return bind(understand(q), messages, (ident,))

    assert read("покажи второй товар").uid == "1"
    assert read("Дай прогноз по строке 3").catalog_id == "c1"
    assert read("а по тому же каналу?").channel == "wb"
    assert read("А по Ozon?").uid is None
    for q in ["Тренд этого товара", "первый товар на Ozon", "строка 4"]:
        with pytest.raises(PeriodIssue):
            read(q)
    with pytest.raises(PeriodIssue):
        read("первый товар", "v2")
