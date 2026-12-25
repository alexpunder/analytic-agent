from dataclasses import replace

from src.agent.runtime import create_runtime
from src.chat.intents import current, understand
from src.skills.routing import select
from src.tools.working_owners import working_chat_tools


def test_bounded_skill_context():
    runtime = create_runtime()
    assert len(runtime.skills.list()) == 24
    assert "business_decisions" in {skill.name for skill in runtime.skills.list()}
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


def test_published_contracts_and_no_fallback_to_unrelated_tools():
    from src.skills.routing import scope_tools

    runtime = create_runtime()
    for prompt, tool, keyword in [
        ("Покажи выручку WB и Ozon", "measure_performance", "единицами"),
        ("Каков WAPE прогноза?", "review_forecast", "forecast_ref"),
        ("Что посоветуешь для WB?", "recommend_next_step", "гипотезами"),
    ]:
        intent = understand(prompt)
        token = current.set(intent)
        try:
            tools = working_chat_tools(runtime).agent_tools()
            chosen = scope_tools(tools, intent)
            assert [x.name for x in chosen] == [tool]
            assert keyword in chosen[0].description
            assert chosen[0].function_schema.json_schema["properties"] == {}
            assert scope_tools([x for x in tools if x.name != tool], intent) == []
        finally:
            current.reset(token)


def test_only_chosen_decision_operation_is_published():
    from src.chat.strategy import TITLES
    from src.tools.analysis import register_analysis
    from src.tools.registry import ToolRegistry

    for name in TITLES:
        task = replace(understand("Проверь сценарий компании"), study_action=name)
        token = current.set(task)
        try:
            registry = ToolRegistry()
            register_analysis(registry, None, None, None, None, None)
            (published,) = registry.agent_tools()
            assert published.name == name
            assert not published.function_schema.json_schema["properties"]
            assert (
                "source_refs" in published.description
                and "условные" in published.description.lower()
            )
        finally:
            current.reset(token)
