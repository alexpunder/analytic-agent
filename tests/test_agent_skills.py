from dataclasses import replace

from src.agent.runtime import create_runtime
from src.chat.intents import current, understand
from src.skills.routing import select
from src.tools.working_owners import working_chat_tools


def test_bounded_skill_context():
    runtime = create_runtime()
    assert len(runtime.skills.list()) == 23
    for skill in runtime.skills.list():
        assert "Пример" in runtime.skills.read(skill.name).instructions
    intent = understand(
        "Хватит ли запаса на WB, проверь HHI, пропуски и разложи выручку"
    )
    token = current.set(intent)
    try:
        runtime = replace(runtime, tools=working_chat_tools(runtime))
        names, context = select(runtime, intent)
        assert len(names) == 3 and len(context) <= 2100
        expected = {f"{s.name}@{s.version}" for s in runtime.skills.list()}
        assert set(names) <= expected
        assert "simulate_scenario" not in runtime.tools.names
    finally:
        current.reset(token)
