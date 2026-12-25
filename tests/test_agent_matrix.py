from collections import Counter

from scripts.check_agent_matrix import matrix
from scripts.desktop_cases import CASES


def test_independent_prompts_and_balanced_groups():
    regular = list(matrix(False))
    control = list(matrix(True))
    assert len(regular) == 90 and len(control) == 60
    assert len({q for _, q, _, _ in regular + control} | {q for q, _ in CASES}) >= 179
    counts = Counter(c for c, *_ in regular + control)
    counts.update(
        calendar=5,
        archive=4,
        metrics=1,
        comparisons=5,
        products=6,
        forecasts=5,
        production=3,
        guards=1,
    )
    assert list(counts.values()) == [20, 15, 20, 15, 15, 15, 10, 20, 10, 15, 15, 10]
    assert all(q and tool and expected for _, q, tool, expected in regular + control)
    assert not {q for _, q, _, _ in regular}.intersection(q for _, q, _, _ in control)


def test_forecast_does_not_depend_on_wall_clock():
    import asyncio
    from datetime import UTC, datetime

    from scripts.check_agent_matrix import (
        create_runtime,
        seed,
        synthetic,
        working_chat_tools,
    )
    from src.chat.actions import archive
    from src.reports.owners.focus import forecast_focus, report_focus
    from src.tools.products import archived_projection

    async def verify():
        with synthetic(fixed=True):
            runtime = create_runtime()
            _, dialog = await seed(runtime)
            focus = report_focus(dialog.history)
            ref = forecast_focus(dialog.history, focus[0])
            p = await archived_projection(archive(runtime.settings), focus[0], ref)
            assert p.captured == datetime(2026, 12, 24, 12, tzinfo=UTC)
            f = next(
                d.function
                for d in working_chat_tools(runtime, focus, ref).definitions
                if d.name == "plan_products"
            )
            v = await f()
            assert v.plan_id and len(v.facts) == 9
            assert "за весь план" in v.facts[0].text
            assert sum(f.id.startswith("plan-") for f in v.facts) == 8

    asyncio.run(verify())
