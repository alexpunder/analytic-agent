"""Дополнительные составные запросы на рабочих профилях. Без изменения основных оценок."""

import argparse
import asyncio
import json

from scripts.pilot09.cases import batch
from scripts.pilot09.fixtures import profile, seed
from scripts.pilot09.meter import session
from scripts.pilot09.score import normalize
from src.chat.messages import new_dialog
from src.chat.turn import Chat


async def run(name, paid=False):
    """Проверить предложение модели, шаги кода и версию результата для двух типов поручений."""
    with session(name, paid) as (folder, meter):
        for index in range(3):
            case = next(c for c in batch(False) if c.id.endswith("-" + str(index)))
            with profile(case) as (runtime, catalog):
                await seed(runtime, catalog)
                channel = case.channel
                for mode in ("coverage", "plan", "recommend"):
                    chat = Chat(runtime, new_dialog())
                    if mode == "plan":
                        first = await chat.ask(f"Выручка {channel} за прошлую неделю")
                        prompt = f"Сделай прогноз продаж артикула {case.sku} в канале {channel} на 4 недели и рассчитай план выпуска и сырья."
                        steps = ["analyze_products", "plan_products"]
                    else:
                        first = None
                        prompt = (
                            f"Сколько денег принёс канал {channel} за прошлую неделю и "
                            + (
                                "проверь полноту данных"
                                if mode == "coverage"
                                else "порекомендуй, что проверить"
                            )
                        )
                        steps = [
                            "measure_performance",
                            "check_coverage"
                            if mode == "coverage"
                            else "recommend_next_step",
                        ]
                    a = await chat.ask(prompt)
                    bill = meter()
                    evidence = {
                        e["tool"]
                        for e in a.evidence
                        if e.get("refs") and e.get("report") == a.owner_report_id
                    }
                    text = normalize(a.content)
                    checks = {
                        "complete": a.execution == {"steps": steps, "completed": 2},
                        "facts": set(steps) <= evidence and not a.failed,
                        "route": bill["routes"]
                        == ([] if mode == "plan" else ["dialogue_decision"]),
                        "result": bool(
                            first.owner_report_id == a.owner_report_id
                            and a.forecast_ref
                            and "24 шт" in text
                            and "48 г" in text
                        )
                        if first
                        else "1000 ₽" in text,
                    }
                    row = {
                        "index": index,
                        "mode": mode,
                        "checks": checks,
                        "passed": all(checks.values()),
                        "meter": bill,
                    }
                    print(index, mode, checks, flush=True)
                    with (folder / "chains.jsonl").open("a", encoding="utf-8") as file:
                        print(json.dumps(row), file=file)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name")
    parser.add_argument("--paid", action="store_true")
    asyncio.run(run(**vars(parser.parse_args())))
