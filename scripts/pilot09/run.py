"""Изолированная проверка рабочего чата. Сеть модели открывается только с --paid."""

import argparse
import asyncio
import json
import re
from collections import Counter
from time import perf_counter

from scripts.pilot09.cases import batch, goals
from scripts.pilot09.fixtures import profile, seed
from scripts.pilot09.meter import session
from scripts.pilot09.score import grade, normalize
from src.agent.budget import BudgetExceeded
from src.chat.actions import archive
from src.chat.documents import document_path
from src.chat.history import open_dialog
from src.chat.messages import new_dialog
from src.chat.turn import Chat
from src.reports.owners.grounding import _literal, owner_parts
from src.reports.owners.summary import OwnerReportView
from src.reports.study import read_study
from src.tools.products import archived_projection


async def inspect_turn(chat, first, answer):
    """Сверить сообщение с локальными версиями, результатами инструментов и файлами."""
    store = archive(chat.runtime.settings)
    ident = answer.owner_report_id
    report = await store.get(ident) if ident else None
    parts = owner_parts(chat.dialog.history[first:])
    steps = getattr(answer, "execution", None)
    tools = [p.tool_name for p in parts]
    evidence = [e for e in answer.evidence if e.get("refs")]
    linked = {(e["tool"], e["fact"]) for e in evidence if e["report"] == ident}
    facts = []
    grounded = True
    for part in parts:
        view = (
            OwnerReportView.model_validate_json(part.content)
            if isinstance(part.content, str)
            else OwnerReportView.model_validate(part.content)
        )
        for f in view.facts:
            if _literal(f.text) in answer.content:
                facts.append(normalize(_literal(f.text)))
                if (
                    not f.source_refs
                    or not view.run
                    or view.run.id != ident
                    or (part.tool_name, f.id) not in linked
                ):
                    grounded = False
    pdf = False
    if answer.attachment and answer.document_name:
        path = await document_path(chat.runtime.settings, answer)
        pdf = path.name == answer.document_name and path.read_bytes().startswith(
            b"%PDF-"
        )
    selection = getattr(answer, "selection", {})
    record = {
        "report": ident,
        "text": answer.content,
        "failed": answer.failed,
        "period": str(report.context.periods.current.start) if report else None,
        "attachment": answer.attachment,
        "pdf": pdf,
        "charts": len(answer.plots),
        "tools": tools,
        "arguments": [
            p.args_as_dict()
            for m in chat.dialog.history[first:]
            for p in m.parts
            if getattr(p, "part_kind", None) == "tool-call"
        ],
        "verified": bool(
            report
            and linked
            and len(evidence) == len([x for x in evidence if x["report"] == ident])
        ),
        "grounded": bool(grounded and facts),
        "complete": not steps or steps["completed"] == len(steps["steps"]),
        "plan": bool(selection.get("plan")),
        "model": answer.model_usage,
        "steps": steps,
        "questions": bool(
            answer.period_question_id
            or re.search("уточните|укажите|выберите", answer.content, re.I)
        ),
    }
    if answer.forecast_ref and ident:
        f = await archived_projection(store, ident, answer.forecast_ref)
        if f:
            record["forecast"] = {
                "label": f.label,
                "channel": f.channel,
                "horizon": f.horizon,
                "safe": all(d < (f.history_cutoff or f.cutoff) for d in f.history),
                "prep": len(f.preparation),
                "total": str(sum(f.predictions.values())),
            }
    if selection.get("study_id"):
        s = await read_study(store, ident, selection["catalog"], selection["study_id"])
        selected = s.computation.search.selected if s.computation.search else ()
        record["study"] = {
            "id": s.id,
            "parent": s.parent,
            "snapshot": s.snapshot,
            "scenario": s.request.scenario.model_dump(mode="json"),
            "balance": all(
                w.fulfilled + w.shortage == w.demand
                and w.revenue == 100 * w.fulfilled
                and w.margin == 40 * w.fulfilled
                for w in s.result.weeks
            )
            if not s.request.scenario.price_pct
            else all(w.fulfilled + w.shortage == w.demand for w in s.result.weeks),
            "budget": str(s.request.purchase_budget),
            "count": len(selected),
            "policy": s.result.policy.model_dump(mode="json"),
            "first": selected[0].policy.model_dump(mode="json") if selected else None,
            "feedback": s.feedback.stop if s.feedback else None,
        }
    return record


def classify(row):
    if row["failed"]:
        return "technical_error"
    if all(row["checks"].values()):
        return "passed"
    if not row["complete"]:
        return "partial"
    if row["questions"]:
        return "clarification"
    if row["verified"] and not row["grounded"]:
        return "hallucination"
    if not row["report"]:
        return "unsupported"
    return "wrong_result"


def intro(case):
    if case.group in ("report", "dialogue") or (
        case.group == "free" and goals(case)[0] == "ask"
    ):
        return []
    if case.expected == "actual":
        return [
            f"Прогноз продаж {case.sku} в канале {case.channel} на 4 недели за неделю с 16.11.2026"
        ]
    if case.expected in ("materials", "lead", "week") and case.group in (
        "production",
        "forecast",
    ):
        return [
            f"Прогноз продаж {case.sku} в канале {case.channel} на 4 недели за прошлую неделю"
        ]
    return [f"Выручка {case.channel} за прошлую неделю"]


async def exercise(runtime, case, meter):
    chat = Chat(runtime, new_dialog())
    warm = []
    for q in intro(case):
        a = await chat.ask(q)
        warm.append({"setup": q, "ready": bool(a.owner_report_id), "meter": meter()})
    turns = []
    for i, (prompt, goal) in enumerate(zip(case.turns, goals(case), strict=True)):
        if i == 3:
            chat.dialog = await open_dialog(runtime.memory, chat.dialog.id)
        start = perf_counter()
        first = len(chat.dialog.history)
        answer = await chat.ask(prompt)
        seconds = round(perf_counter() - start, 3)
        bill = meter()
        row = await inspect_turn(chat, first, answer)
        row.update(prompt=prompt, goal=goal, meter=bill, seconds=seconds)
        row["checks"] = grade(case, goal, row, turns[-1] if turns else None)
        row["status"] = classify(row)
        turns.append(row)
    return {
        "case": case.id,
        "group": case.group,
        "warm": warm,
        "turns": turns,
        "passed": all(t["status"] == "passed" for t in turns),
    }


async def run(name, heldout=False, paid=False, only=None):
    """Запустить заданные карточки в новых беседах, сохранять только синтетические данные."""
    chosen = [c for c in batch(heldout) if not only or c.id in only]
    if not chosen or only and len(chosen) != len(only):
        raise ValueError("Проверьте состав заданий")
    counts = Counter()
    with session(name, paid) as (folder, meter):
        for index in range(5):
            cards = [c for c in chosen if c.id.endswith(f"-{index}")]
            if not cards:
                continue
            with profile(cards[0]) as (runtime, catalog):
                await seed(runtime, catalog)
                for case in cards:
                    try:
                        result = await exercise(runtime, case, meter)
                    except BudgetExceeded:
                        print("budget_stopped", case.id, flush=True)
                        raise
                    with (folder / "cases.jsonl").open("a", encoding="utf-8") as file:
                        print(
                            json.dumps(result, ensure_ascii=False, default=str),
                            file=file,
                        )
                    counts["passed"] += result["passed"]
                    counts["cases"] += 1
                    counts["http"] += sum(
                        t["meter"]["http"] for t in result["turns"] + result["warm"]
                    )
                    print(case.id, dict(counts), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name")
    parser.add_argument("--paid", action="store_true")
    parser.add_argument("--heldout", action="store_true")
    parser.add_argument("--only", nargs="+")
    asyncio.run(run(**vars(parser.parse_args())))
