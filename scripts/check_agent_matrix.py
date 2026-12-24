"""Первая попытка на каждом из 150 дополнительных заданий через рабочий Chat.ask."""

import argparse
import asyncio
import json
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from scripts.desktop_cases import synthetic
from src.agent.budget import evaluation
from src.agent.runtime import create_runtime
from src.chat.messages import new_dialog
from src.chat.summaries import summary_cards
from src.chat.turn import Chat
from src.tools.working_owners import working_chat_tools

ROOT = Path(__file__).resolve().parents[1]


def matrix(holdout):
    category = None
    for line in (
        Path(__file__)
        .with_name("agent_cases.txt")
        .read_text(encoding="utf-8")
        .splitlines()
    ):
        if line.startswith("# "):
            category = line[2:]
        elif line and line.startswith("!") == holdout:
            q, tools, *expected = line.lstrip("!").split("|")
            yield category, q, tools, expected


async def seed(runtime):
    c = Chat(runtime, new_dialog())
    summary = await c.ask("Неделя", card=summary_cards()[0])
    assert summary.owner_report_id and summary.document_name
    dialog = c.dialog.model_copy(deep=True)
    ops = working_chat_tools(runtime, (summary.owner_report_id,))
    func = next(d.function for d in ops.definitions if d.name == "analyze_products")
    args = {
        "action": "predict",
        "query": "TEA6",
        "channel": "wb",
        "level": "product",
        "horizon": 4,
    }
    view = await func(**args)
    assert view.forecast_ref
    tool = ToolCallPart("analyze_products", args)
    dialog.history.extend(
        [
            ModelRequest(parts=[UserPromptPart("Дай прогноз TEA6 для WB на 4 недели")]),
            ModelResponse(parts=[tool]),
            ModelRequest(
                parts=[
                    ToolReturnPart(
                        tool.tool_name,
                        view.model_dump(mode="json"),
                        tool_call_id=tool.tool_call_id,
                    )
                ]
            ),
            ModelResponse(
                parts=[TextPart(view.facts[0].text)],
                metadata={"owner_report_id": summary.owner_report_id},
            ),
        ]
    )
    return c.dialog, dialog


async def run(holdout):
    with synthetic(fixed=True) as state:
        runtime = create_runtime()
        base, forecast = await seed(runtime)
        for n, (category, q, tools, expected) in enumerate(
            matrix(holdout), 121 if holdout else 31
        ):
            dialog = (
                forecast
                if category in ("forecasts", "diagnosis", "production")
                else base
            ).model_copy(deep=True, update={"id": str(uuid4())})
            chat = Chat(runtime, dialog)
            index = len(dialog.history)
            loads = state.collections
            start = perf_counter()
            result = await chat.ask(q)
            calls = [
                p.tool_name
                for m in dialog.history[index:]
                for p in m.parts
                if isinstance(p, ToolCallPart)
            ]
            text = (
                result.content.casefold().replace(chr(160), " ").replace(chr(8239), " ")
            )
            missing = [token for token in expected if token.casefold() not in text]
            valid = not result.failed and not missing
            if tools in ("-", "confirm"):
                valid = (
                    valid
                    and not calls
                    and bool(getattr(result, "send_to", None)) == (tools == "confirm")
                )
            else:
                valid = valid and set(tools.split("+")) == set(calls)
            if category == "archive":
                valid = valid and loads == state.collections
            if category == "calendar" and tools != "-":
                valid = valid and bool(result.document_name)
            if "recommend_next_step" in calls and "рекомендация ·" in text:
                valid = valid and any(
                    x.get("tool") == "recommend_next_step" and x.get("refs")
                    for x in result.evidence
                )
            print(
                json.dumps(
                    {
                        "case": n,
                        "category": category,
                        "valid": bool(valid),
                        "seconds": round(perf_counter() - start, 2),
                        "missing": missing,
                        "calls": calls,
                        "loads": state.collections - loads,
                        "usage": result.model_usage,
                        "text": text[:500] if not valid else "",
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--paid", required=True, action="store_true")
    parser.add_argument("--holdout", action="store_true")
    parser.add_argument("--series", required=True)
    args = parser.parse_args()
    with evaluation(ROOT / "data" / "ag-budget.sqlite3", args.series):
        asyncio.run(run(args.holdout))
