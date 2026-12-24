"""python -m scripts.check_desktop_agent --paid. Only synthetic cases, no mail."""

import argparse
import asyncio
import json
from pathlib import Path
from time import perf_counter

from pydantic_ai.messages import ToolCallPart

from scripts.desktop_cases import CASES, synthetic
from src.agent.budget import evaluation
from src.agent.runtime import create_runtime
from src.chat.history import open_dialog
from src.chat.messages import new_dialog
from src.chat.summaries import summary_cards
from src.chat.turn import Chat
from src.reports.owners.focus import last_view, report_focus
from src.reports.owners.periods import moscow_today


async def run(selected, series="baseline"):
    with evaluation(
        Path(__file__).resolve().parents[1] / "data" / "ag-budget.sqlite3", series
    ):
        await run_cases(selected)


async def run_cases(selected):
    with synthetic(fixed=True) as state:
        runtime = create_runtime()
        chat = Chat(runtime, new_dialog())
        saved = None
        for n, (prompt, expected) in enumerate(CASES, 1):
            if n not in selected:
                continue
            if n in (1, 2, 3, 4, 5, 6, 7, 12, 17, 18, 19, 24, 28, 29):
                chat = Chat(runtime, new_dialog())
            if n in (12, 17, 18, 19, 24, 29):
                await chat.ask("Неделя", card=summary_cards()[0])
            if n == 21 and saved:
                chat = saved
            if n == 27:
                chat.dialog = await open_dialog(runtime.memory, chat.dialog.id)
            state.fail = n == 28
            if n == 28:
                from unittest.mock import AsyncMock, patch

                from src.reports.owners.store import OwnerReportStore

                missing = patch.object(
                    OwnerReportStore, "known_sellers", AsyncMock(return_value=None)
                )
                missing.start()
            before = state.collections
            count = len(chat.dialog.history)
            old = report_focus(chat.dialog.history)
            t = perf_counter()
            answer = await chat.ask(prompt)
            if n == 28:
                missing.stop()
            if n == 17:
                saved = chat
            elapsed = perf_counter() - t
            history = chat.dialog.history[count:]
            calls = [
                (
                    p.tool_name,
                    {
                        k: v
                        for k, v in p.args_as_dict().items()
                        if k not in ("report_id", "reference_id")
                    },
                )
                for m in history
                for p in m.parts
                if isinstance(p, ToolCallPart)
            ]
            view = last_view(history)
            run = view.run if view else None
            record = {
                "case": n,
                "failed": answer.failed,
                "today": moscow_today().isoformat(),
                "seconds": round(elapsed, 2),
                "calls": calls,
                "usage": answer.model_usage,
                "expected": expected,
                "loads": state.collections - before,
                "retained": bool(old and old[0] == answer.owner_report_id),
                "revision": run.revision if run else None,
                "document": answer.document_name,
                "confirm": getattr(answer, "send_to", None),
                "text": answer.content,
            }
            print(json.dumps(record, ensure_ascii=False, default=str), flush=True)
            if answer.failed and not calls and not answer.model_usage:
                raise RuntimeError("Проверка прервана из-за ошибки")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--paid", action="store_true", required=True)
    parser.add_argument("cases", type=int, nargs="*")
    parser.add_argument("--series", default="baseline")
    args = parser.parse_args()
    asyncio.run(run(args.cases or range(1, 31), args.series))
