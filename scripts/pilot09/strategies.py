"""Пять режимов поиска на общих условиях. Платные подсказки только с --paid."""

import argparse
import asyncio
import json
from datetime import timedelta
from decimal import Decimal
from random import Random
from time import perf_counter

from scripts.pilot09.meter import session
from src.agent.strategy_search import investigate
from src.analytics.linked import DecisionPolicy, ScenarioDefinition
from src.analytics.optimization import (
    action_cost,
    best,
    evaluate,
    optimize,
    verify_choice,
)
from src.analytics.policies import OptimizationRequest, candidates
from src.analytics.production_plan import Receipt, Stock
from src.analytics.simulation import Trial, fingerprint, trajectories
from tests.test_portfolio_stress import ORIGIN, portfolio

GOALS = ("margin", "shortage", "stock")


def example(index):
    """Четыре сочетания условий, три критерия выбора в каждом."""
    data = portfolio(4)
    demand, days, hours, price = (
        (35, 0, 0, 10),
        (-30, 7, -10, 5),
        (65, 7, -25, -10),
        (-45, 14, 10, 20),
    )[index // 3]
    stock = dict(data.inputs.stock)
    raw = next(iter(stock))
    stock[raw] = Stock(
        physical=82,
        receipts=(
            Receipt(
                id="order",
                kind="purchase",
                due=ORIGIN + timedelta(days=14),
                quantity=88,
            ),
        ),
    )
    data = data.model_copy(
        update={"inputs": data.inputs.model_copy(update={"stock": stock})}
    )
    scenario = ScenarioDefinition(
        demand_pct=demand,
        delivery_delay=days,
        capacity_pct=hours,
        price_pct=price,
        channel="wb",
    )
    return data, OptimizationRequest(
        scenario=scenario,
        goal=GOALS[index % 3],
        holding_rate=2,
        seed=901 + index,
        limit=48,
    )


def assess(data, job, p, index):
    """Сравнить среднее целевого показателя на одинаковых блоках ошибок и отдельном стрессе."""
    rng = Random(index + 800)
    errors = tuple(tuple(rng.randint(-2, 2) for _ in data.lines) for _ in range(52))
    trial = Trial(
        digest=fingerprint(data),
        policy=p,
        scenario=job.scenario,
        seed=551,
        count=100,
        residuals=errors,
    )
    values = []
    for result in trajectories(data, trial):
        values.append(
            (
                action_cost(result, job) - result.total("margin"),
                result.total("shortage"),
                result.average_inventory,
            )[index % 3]
        )
    stress = job.scenario.model_copy(
        update={
            "delivery_delay": job.scenario.delivery_delay + 7,
            "demand_pct": job.scenario.demand_pct + 20,
        }
    )
    changed = evaluate(data, job.model_copy(update={"scenario": stress}), p)
    return sum(values) / Decimal(len(values)), changed.objectives()[index % 3]


def compare(data, job, extra, index):
    """Ограничить поиски одной сеткой и одинаковым числом уникальных оценок."""
    choices = {
        "baseline": evaluate(data, job, DecisionPolicy()),
        "adapt": evaluate(data, job, DecisionPolicy(allocation="adapt")),
    }
    for mode, suggestions in [("local", ()), ("first", extra[:1]), ("feedback", extra)]:
        if mode != "local" and not suggestions:
            continue
        search = optimize(data, job, proposals=suggestions)
        assert not search.timed_out
        assert len({x.policy for x in search.attempts}) == len(search.attempts) == 48
        choices[mode] = search.selected[0]
    grid = [evaluate(data, job, p) for p in candidates(job)]
    assert len(grid) == 60
    choices["grid"] = best(grid, job.goal)[0]
    cache = {}
    results = {}
    for mode, choice in choices.items():
        verify_choice(data, job, choice)
        if choice.policy not in cache:
            cache[choice.policy] = assess(data, job, choice.policy, index)
        risk, stress = cache[choice.policy]
        results[mode] = {
            "primary": choice.objectives()[index % 3],
            "risk": risk,
            "stress": stress,
            "result": choice.model_dump(mode="json"),
        }
    return results


async def run(name, paid=False):
    """Сохранить синтетические результаты в отдельной серии, без повторных вызовов для первого предложения."""
    with session(name, paid) as (folder, meter):
        for i in range(12):
            data, job = example(i)
            start = perf_counter()
            feedback = await investigate(data, job) if paid else None
            bill = meter()
            extra = [t.policy for t in feedback.attempts[1:]] if feedback else []
            assert len(extra) <= bill["http"] <= 5
            item = {
                "case": i,
                "meter": bill,
                "job": job.model_dump(mode="json"),
                "feedback": feedback.model_dump(mode="json") if feedback else None,
                "modes": compare(data, job, extra, i),
                "seconds": round(perf_counter() - start, 3),
            }
            with (folder / "strategies.jsonl").open("a", encoding="utf-8") as file:
                print(json.dumps(item, default=str, ensure_ascii=False), file=file)
            print(i, bill["http"], len(extra), item["seconds"], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name")
    parser.add_argument("--paid", action="store_true")
    asyncio.run(run(**vars(parser.parse_args())))
