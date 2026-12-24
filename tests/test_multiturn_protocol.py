import pytest

from scripts.multiturn_cases import dialogues
from scripts.multiturn_field import free_dialogues
from scripts.multiturn_report import object_matches, summarize


def test_separated_dialogues():
    work = dict(dialogues("work"))
    blind = dict(dialogues("holdout"))
    field = dict(free_dialogues())
    assert len(work) == 48 and len(blind) == 24 and len(field) == 12
    assert not work.keys() & blind.keys()
    cases = [
        tuple(question for goal, question in path)
        for path in (work | blind | field).values()
    ]
    assert len(set(cases)) == 84 and all(5 <= len(case) <= 10 for case in cases)
    assert dict(dialogues("before")) == dict(dialogues("after"))


def test_incomplete_or_cloned_attempt_cannot_pass():
    with pytest.raises(ValueError):
        summarize("before", [])
    rows = [
        {
            "case": f"{key}-{j}",
            "dialog": "not-independent",
            "meter": {"uncertain": False},
        }
        for key, path in dialogues("after")
        for j in range(1, len(path) + 1)
    ]
    with pytest.raises(ValueError, match="изоляция"):
        summarize("after", rows)


def test_offline_summary_keeps_paid_usage_mandatory():
    rows = [
        {
            "case": f"{key}-{j}",
            "dialog": key,
            "meter": {"uncertain": False, "http": 0, "charge": 0},
            "valid": True,
            "goal": goal.split(":")[-1],
            "seconds": 1,
            "checks": {"period": True, "refs": True},
        }
        for key, path in dialogues("after")
        for j, (goal, _) in enumerate(path, 1)
    ]
    report = summarize("after", rows)
    assert report["dialogs"] == [8, 8]
    assert report["http"] == report["input"] == report["output"] == 0
    rows[0]["meter"]["http"] = 1
    with pytest.raises(ValueError, match="токенах"):
        summarize("after", rows)


def test_missing_object_is_a_miss_when_the_question_names_it():
    checks = {"wb": True}
    assert object_matches({"goal": "both", "checks": checks}) is False
    assert object_matches({"goal": "f4", "checks": checks}) is False
    assert object_matches({"goal": "wb", "checks": checks}) is True
    assert object_matches({"goal": "quality", "checks": checks}) is None


@pytest.mark.anyio
async def test_previous_regressions_18_30_79(monkeypatch, capsys):
    """Повтор именно трёх отклонений старого протокола с исходными критериями."""
    import json

    from scripts import check_agent_matrix
    from scripts.check_desktop_agent import run_cases
    from scripts.desktop_score import valid
    from src.agent.yandex import YandexSettings

    def offline(*args):
        raise AssertionError("Ожидался локальный ответ")

    monkeypatch.setattr(YandexSettings, "credentials", offline)
    await run_cases([18, 29, 30])
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [r["case"] for r in rows] == [18, 29, 30]
    assert all(valid(r) for r in rows)
    original = list(check_agent_matrix.matrix(False))[79 - 31]
    monkeypatch.setattr(check_agent_matrix, "matrix", lambda _: [original])
    await check_agent_matrix.run(False)
    assert json.loads(capsys.readouterr().out)["valid"]
