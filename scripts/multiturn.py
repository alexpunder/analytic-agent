"""Приёмка целых диалогов в изолированных профилях. Без --paid сеть модели закрыта."""

import argparse
import asyncio
import json
from contextlib import ExitStack
from datetime import date
from pathlib import Path
from unittest.mock import patch

from scripts.agent_baseline import JOURNAL, ROOT, Measure, write_record
from scripts.agent_field import settings, turn
from scripts.agent_field_score import contains, metrics, normalize
from scripts.agent_questions import copy_profile
from scripts.desktop_cases import synthetic
from scripts.multiturn_cases import dialogues
from scripts.multiturn_field import free_dialogues
from src.agent.budget import evaluation
from src.agent.runtime import create_runtime
from src.chat.actions import archive
from src.chat.history import open_dialog
from src.chat.messages import new_dialog
from src.chat.turn import Chat
from src.reports.assortment import latest
from src.reports.owners.focus import last_view
from src.reports.owners.hybrid import HybridWeekService
from src.reports.owners.periods import turn_day
from src.reports.product_forecast import selection
from src.tools.calendar import resolved
from src.tools.products import archived_projection

DATES = {
    "week": "2026-12-14",
    "month": "2026-11-01",
    "june": "2026-06-01",
    "half": "2026-01-01",
    "year": "2025-01-01",
}


async def grade(chat, answer, row, goal, span, start):
    """Проверить привязку к версии, действие, число и основания текущего хода."""
    text = normalize(answer.content)
    checks = {"answer": bool(text) and not answer.failed}
    if goal in ("ask", "ask_item", "bad"):
        words = {"ask": "период", "ask_item": "товар", "bad": "закрыт"}
        return checks | {"question": words[goal] in text and not answer.owner_report_id}
    store = archive(chat.runtime.settings)
    report = await store.get(answer.owner_report_id) if answer.owner_report_id else None
    if not report:
        return checks | {"report": False}
    current = report.context.periods.current
    checks["period"] = str(current.start) == DATES[span] and getattr(
        current, "kind", "week"
    ) == {"june": "week", "half": "half_year"}.get(span, span)
    checks["refs"] = bool(row["evidence"]) and all(
        x["report"] == report.id for x in answer.evidence
    )
    tools = row["tools"]
    view = last_view(chat.dialog.history[start:])
    if goal in ("wb", "ozon", "both", "compound"):
        for channel in (
            ("wb", "ozon")
            if goal == "both"
            else ("wb" if goal == "compound" else goal,)
        ):
            label = "wildberries" if channel == "wb" else "ozon"
            checks[channel] = any(
                (label in line or channel in line)
                and contains(line, metrics(report, channel + ".revenue"))
                and "₽" in line
                for line in text.splitlines()
            )
        if goal == "compound":
            checks["both"] = {"check_coverage", "measure_performance"} <= set(tools)
    elif goal in ("compare", "yoy", "back"):
        base = "year_ago" if goal == "yoy" else "previous"
        checks["base"] = any(
            a.get("baseline", "previous") == base for a in row["arguments"]
        )
        checks["compare"] = (
            "compare_revenue" in tools and "изменен" in text and "₽" in text
        )
    elif goal == "rank":
        checks["rank"] = (
            "analyze_products" in tools
            and len(getattr(answer, "selection", {}).get("rows", [])) == 3
        )
    elif goal in ("p4", "p5", "p6"):
        i = int(goal[1])
        checks["sku"] = (
            "analyze_products" in tools
            and "tea" + str(i) in text
            and contains(text, 20 + 4 * i)
            and contains(text, i)
        )
    elif goal.startswith("f"):
        ref = answer.forecast_ref
        projection = await archived_projection(store, report.id, ref) if ref else None
        checks["forecast"] = bool(
            projection
            and projection.horizon == int(goal[1:])
            and projection.channel == "wb"
            and "шт" in text
            and contains(text, sum(projection.predictions.values()))
        )
    elif goal in ("plan", "plan_pair"):
        checks["plan"] = bool(
            view and view.plan_id and "выпуск" in text and "лист" in text
        )
        if goal == "plan_pair":
            checks["pair"] = "analyze_products" in tools and "прогноз" in text
    else:
        checks["route"] = {
            "quality": "check_coverage",
            "define": "define_metric",
            "review": "review_forecast",
            "recommend": "recommend_next_step",
        }[goal] in tools
    return checks


async def run_series(folder, phase, paid=False):
    """Не передавать эталоны модели. При отказе сохранять исходную попытку."""
    real = phase in ("before", "after", "field")
    with ExitStack() as stack:
        if paid:
            if not JOURNAL.is_file() or not folder.name.startswith("mt-"):
                raise ValueError(
                    "Для платной серии нужен существующий общий журнал и префикс mt-."
                )
            meter = Measure(stack.enter_context(evaluation(JOURNAL, folder.name)))
            if meter.usage()["http"]:
                raise ValueError("Серия уже есть в журнале. Выберите новый номер.")
        else:
            stack.enter_context(
                patch(
                    "src.agent.yandex.YandexSettings.credentials",
                    side_effect=AssertionError("paid disabled"),
                )
            )
        if real:
            stack.callback(turn_day.reset, turn_day.set(date(2026, 12, 24)))
            meta, _ = copy_profile(folder.parent / "av2-field", folder)
            runtime = create_runtime(settings(folder))

            async def pinned(service, request, *, refresh=False):
                if not refresh:
                    for key in ("w51", "nov"):
                        v = await service.store.status(meta["versions"][key]["report"])
                        if resolved(request).matches(v.period):
                            return v
                raise ValueError("Вне контрольного архива")

            stack.enter_context(
                patch.object(HybridWeekService, "resolve_owner_report", pinned)
            )
            stack.enter_context(patch("src.chat.documents.PROJECT_ROOT", folder))
        else:
            stack.enter_context(synthetic(fixed=True))
            runtime = create_runtime()
        for key, path in free_dialogues() if phase == "field" else dialogues(phase):
            if phase == "language" and key not in ("C03", "C04"):
                continue
            chat = Chat(runtime, new_dialog())
            span = None
            level = None
            last_forecast = None
            for index, (goal, question) in enumerate(path, 1):
                if ":" in goal:
                    span, goal = goal.split(":")
                if index == 4:
                    chat.dialog = await open_dialog(runtime.memory, chat.dialog.id)
                start = len(chat.dialog.history)
                answer, _, row = await turn(chat, question)
                row["pending"] = (getattr(answer, "dialogue", None) or {}).get(
                    "pending"
                )
                row["execution"] = getattr(answer, "execution", None)
                row["version"] = answer.owner_report_id
                row["model"] = "qwen4-35b-a3b" if paid else None
                usage = (
                    meter.usage()
                    if paid
                    else {"uncertain": False, "http": 0, "charge": 0}
                )
                checks = await grade(chat, answer, row, goal, span, start)
                if goal.startswith("f") or goal == "plan_pair":
                    if "групп" in question:
                        level = "group"
                    elif "канала" in question:
                        level = "channel"
                    elif "TEA5" in question or "этого товара" in question:
                        level = "product"
                    last_forecast = answer.forecast_ref
                    if last_forecast:
                        catalog = await latest(
                            archive(runtime.settings),
                            answer.owner_report_id,
                            version=last_forecast.catalog_id,
                        )
                        product = next(r for r in catalog.rows if r.article == "TEA5")
                        horizon = 4 if goal == "plan_pair" else int(goal[1:])
                        row["expected_selection"] = last_forecast.key == selection(
                            product, level, horizon
                        )
                    else:
                        row["expected_selection"] = False
                if goal == "review":
                    row["same_forecast"] = bool(
                        last_forecast and answer.forecast_ref == last_forecast
                    )
                if goal == "rank":
                    row["order"] = [
                        r["article"]
                        for r in getattr(answer, "selection", {}).get("rows", [])
                    ] == ["TEA6", "TEA5", "TEA4"]
                record = row | {
                    "case": f"{key}-{index}",
                    "goal": goal,
                    "span": span,
                    "meter": usage,
                    "checks": checks,
                    "valid": all(checks.values())
                    and all(
                        row.get(k, True)
                        for k in ("order", "expected_selection", "same_forecast")
                    ),
                }
                write_record(folder / "cases.jsonl", record)
                if not real and not record["valid"]:
                    print(
                        "  ",
                        goal,
                        row["tools"],
                        answer.content[:145],
                        [k for k, v in checks.items() if not v],
                    )
                if paid and sum(
                    r[6] for r in meter.budget.totals() if r[0] == folder.name
                ) >= {"before": 270000, "after": 160000, "blind": 400000}.get(
                    phase, 120000
                ):
                    raise RuntimeError("Порог плановой серии")


def summary(path: Path):
    rows = [
        json.loads(line)
        for line in (path / "cases.jsonl").read_text("utf8").splitlines()
    ]
    groups = {r["case"].split("-")[0] for r in rows}
    bad = {r["case"].split("-")[0] for r in rows if not r["valid"]}
    print(
        path.name,
        len(groups) - len(bad),
        "/",
        len(groups),
        "dialogs",
        sum(r["valid"] for r in rows),
        "/",
        len(rows),
        "turns",
        sum(r["meter"]["http"] for r in rows),
        "HTTP",
        sum(r["meter"]["charge"] for r in rows),
        "x0.0001 RUB",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "phase",
        choices=["work", "before", "after", "blind", "holdout", "language", "field"],
    )
    parser.add_argument("series", type=int)
    parser.add_argument("--paid", action="store_true")
    args = parser.parse_args()
    folder = ROOT / "data" / "agent-review" / f"mt-{args.phase}-{args.series}"
    folder.mkdir(parents=True)
    asyncio.run(run_series(folder, args.phase, args.paid))
    summary(folder)
