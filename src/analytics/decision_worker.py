"""Изолированное выполнение перебора и общих испытаний без сетевых клиентов."""

import asyncio
import multiprocessing
from time import monotonic

from src.analytics.linked import DecisionPolicy, ScenarioDefinition
from src.analytics.optimization import (
    SearchResult,
    StrategyEvaluation,
    evaluate,
    optimize,
)
from src.analytics.risk import RiskSummary, rolling_errors, summarize_risk
from src.analytics.simulation import Trial, fingerprint
from src.reports.owners.base import Contract, Exact


class Computation(Contract):
    search: SearchResult | None = None
    validation: dict[str, tuple[Exact, Exact | None]] = {}
    stresses: dict[str, StrategyEvaluation] = {}
    trial: Trial | None = None
    risk: RiskSummary | None = None
    note: str = ""


def run_cases(snapshot, request, policies, histories, deadline, notify):
    """Проверить найденные решения при другом уровне спроса или выполнить общий эксперимент."""
    if histories is not None:
        errors = rolling_errors(snapshot, histories)
        if len(errors) < 16:
            return Computation(
                note="Меньше 16 общих недель ошибок или отложенный сезон. Доступен только условный стресс без оценки вероятности."
            )
        trial = Trial(
            digest=fingerprint(snapshot),
            scenario=request.scenario,
            policy=policies[0] if policies else DecisionPolicy(),
            residuals=errors,
            seed=request.seed,
        )
        notify("Проверяю 100 общих траекторий…")
        result = summarize_risk(snapshot, trial, deadline=deadline)
        if result.completed < 100:
            return Computation(
                trial=trial,
                note="Меньше ста завершённых испытаний. Условная частота скрыта.",
            )
        return Computation(trial=trial, risk=result)
    search = optimize(
        snapshot,
        request,
        proposals=policies,
        progress=lambda n, total: notify(f"Сравниваю варианты · {n} из {total}"),
        deadline=deadline,
    )
    if not search.selected:
        return Computation(search=search)
    checks = {}
    stresses = {}
    notes = []
    for condition, field, delta, low, high in (
        ("-10", "demand_pct", -10, -100, 500),
        ("10", "demand_pct", 10, -100, 500),
        ("delay", "delivery_delay", 7, 0, 365),
        ("capacity", "capacity_pct", -20, -100, 500),
    ):
        if condition == "capacity" and not snapshot.capacity:
            notes.append("Для проверки потери мощности нет ограничений по часам.")
            continue
        if condition == "delay" and not any(
            x.kind == "purchase" and x.due >= snapshot.inputs.stock_at
            for stock in snapshot.inputs.stock.values()
            for x in stock.receipts
        ):
            notes.append("Нет будущих закупок для проверки дополнительной задержки.")
            continue
        params = request.scenario.model_dump()
        params[field] += delta
        if not low <= params[field] <= high:
            notes.append("Часть проверок выходит за границы допустимых условий.")
            continue
        change = request.model_copy(update={"scenario": ScenarioDefinition(**params)})
        for i, policy in enumerate(
            [DecisionPolicy(), *(r.policy for r in search.selected)]
        ):
            if monotonic() >= deadline:
                notes.append(
                    "Время проверки устойчивости истекло. Часть условий не проверена."
                )
                break
            key = f"{i}/{condition}"
            v = evaluate(snapshot, change, policy)
            stresses[key] = v
            if condition in ("-10", "10") and v.shortage is not None:
                checks[key] = v.shortage, v.margin
    return Computation(
        search=search,
        validation=checks,
        stresses=stresses,
        note=" ".join(dict.fromkeys(notes)),
    )


def _entry(sender, args):
    with sender:
        try:
            result = run_cases(*args, notify=sender.send)
        except (ValueError, ArithmeticError, KeyError):
            sender.send(None)
        else:
            sender.send(result)


async def compute(snapshot, request, policies, histories, deadline, notify):
    """Завершить дочерний процесс и закрыть канал в том числе при отмене или сбое."""
    ctx = multiprocessing.get_context("spawn")
    reader, sender = ctx.Pipe(duplex=False)
    args = (snapshot, request, policies, histories, deadline - 1)
    proc = ctx.Process(target=_entry, args=(sender, args), daemon=True)
    try:
        proc.start()
        sender.close()
        while monotonic() < deadline:
            if reader.poll():
                msg = reader.recv()
                if isinstance(msg, str):
                    notify(msg)
                    continue
                if isinstance(msg, Computation):
                    return msg
                break
            if not proc.is_alive() and not reader.poll():
                break
            await asyncio.sleep(0.06)
        return Computation(note="Перебор прерван. Сохранён только исходный расчёт.")
    except (OSError, EOFError, RuntimeError):
        return Computation(
            note="Фоновый расчёт недоступен. Сохранён только исходный расчёт."
        )
    finally:
        sender.close()
        reader.close()
        if proc.pid:
            if proc.is_alive():
                proc.terminate()
            proc.join(timeout=1)
        if not proc.is_alive():
            proc.close()
