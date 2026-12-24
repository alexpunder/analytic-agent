from scripts.agent_field_cases import protocol
from scripts.agent_unseen import unseen


def test_new_scenarios_are_separate_and_have_parents():
    new = list(unseen())
    fixed = {c.key for c in protocol()}
    assert len({c.key for c in new}) == len(new) == 30
    assert all(
        c.parent in fixed and c.key not in fixed and isinstance(c.expect, tuple)
        for c in new
    )
