"""Бюджетированный поиск по вычислимым правилам. Выбор из проверенных вариантов."""

from decimal import Decimal
from random import Random
from time import monotonic

from src.analytics.linked import DecisionPolicy, simulate
from src.analytics.policies import (
    OptimizationRequest,
    candidates,
    reject_action,
    reject_outcome,
)
from src.reports.owners.base import Contract, Exact
from src.reports.owners.calculations import rounded


class StrategyEvaluation(Contract):
    policy: DecisionPolicy
    margin: Exact | None = None
    known_cost: Exact = Decimal(0)
    transferred: Exact | None = None
    shortage: Exact | None = None
    inventory: Exact | None = None
    fulfilled: Exact | None = None
    reason: str | None = None

    def objectives(self):
        return (
            self.known_cost - self.margin if self.margin is not None else None,
            self.shortage,
            self.inventory,
        )


class SearchResult(Contract):
    attempts: tuple[StrategyEvaluation, ...]
    selected: tuple[StrategyEvaluation, ...]
    exhausted: bool
    timed_out: bool


def action_cost(result, request):
    """Сумма заданных тарифов в рублях на всём пути, включая подготовку.

    Перемещение оплачивается при отправке с общего склада, хранение по
    конечным недельным остаткам готового товара. Неизвестные тарифы в сумму
    не входят. Покупка материала ограничена бюджетом и не вычитается второй
    раз сверх себестоимости. Округление до копеек за весь горизонт.
    """
    cost = result.policy.action_cost
    if result.policy.advance_days:
        if request.expedite_cost is None:
            raise ValueError("Нет тарифа ускорения")
        cost += request.expedite_cost
    if request.transfer_rate is not None:
        cost += result.total("transferred", whole=True) * request.transfer_rate
    if request.holding_rate is not None:
        cost += result.total("end_stock", whole=True) * request.holding_rate
    return rounded(cost)


def evaluate(snapshot, req, policy):
    """Фиксировать также отвергнутые действия. Числа получены только из симуляции."""
    issue = reject_action(policy, req)
    if issue:
        return StrategyEvaluation(policy=policy, reason=issue)
    try:
        r = simulate(snapshot, req.scenario, policy)
    except ValueError:
        return StrategyEvaluation(
            policy=policy, reason="Ограничение сроков, состава или запасов"
        )
    gross = r.total("margin")
    return StrategyEvaluation(
        policy=policy,
        shortage=r.total("shortage"),
        margin=gross,
        known_cost=action_cost(r, req),
        transferred=r.total("transferred", whole=True),
        inventory=rounded(r.average_inventory, 6),
        fulfilled=r.total("fulfilled"),
        reason=reject_outcome(r, req),
    )


def best(attempts, goal):
    """Убрать доминируемые варианты и совпадения. Не сравнивать неизвестную прибыль."""
    valid = [p for p in attempts if not p.reason]
    if not valid:
        return ()
    indexes = (0, 1, 2) if all(x.margin is not None for x in valid) else (1, 2)
    if goal == "margin" and 0 not in indexes:
        return ()

    def score(p):
        return tuple(p.objectives()[i] for i in indexes)

    def dominates(a, b):
        return all(x <= y for x, y in zip(a, b, strict=True)) and a != b

    frontier = {}
    for step in valid:
        values = score(step)
        if values in frontier or any(dominates(v, values) for v in frontier):
            continue
        frontier = {v: s for v, s in frontier.items() if not dominates(values, v)}
        frontier[values] = step
    result = []
    priorities = (
        indexes
        if goal == "tradeoffs"
        else (("margin", "shortage", "stock").index(goal),)
    )
    for i in priorities:
        winner = min(
            frontier.values(), key=lambda x, idx=i: (x.objectives()[idx], score(x))
        )
        if winner not in result:
            result.append(winner)
    return tuple(result)


def optimize(
    snapshot,
    request: OptimizationRequest,
    *,
    proposals=(),
    progress=None,
    deadline=None,
):
    """Сохранить текущий план, отобрать варианты на сетке и проверить локальных соседей."""
    stop = min(deadline or float("inf"), monotonic() + request.seconds)
    grid = list(candidates(request))
    rng = Random(request.seed)
    anchors = [
        DecisionPolicy(allocation=a)
        for a in ("baseline", "adapt", "margin", "proportional")
    ]
    queue = [*anchors[:1], *proposals, *anchors[1:]]
    rng.shuffle(grid)
    queue.extend(grid)
    attempts = []
    seen = set()
    timed_out = False
    pivot = max(4, request.limit * 2 // 3)
    while queue and len(attempts) < request.limit:
        policy = queue.pop(0)
        if policy in seen:
            continue
        if attempts and monotonic() >= stop:
            timed_out = True
            break
        seen.add(policy)
        attempts.append(evaluate(snapshot, request, policy))
        if progress:
            progress(len(attempts), min(request.limit, len(grid) + len(proposals)))
        if len(attempts) == pivot and request.limit < len(grid):
            for winner in best(attempts, request.goal):
                for diff in (-10, 10):
                    amount = winner.policy.output_pct + diff
                    if -100 <= amount <= 200:
                        queue.insert(
                            0, winner.policy.model_copy(update={"output_pct": amount})
                        )
    chosen = best(attempts, request.goal)
    for item in chosen:
        if evaluate(snapshot, request, item.policy) != item:
            raise ValueError("Повторная проверка не совпала с результатом поиска")
    return SearchResult(
        attempts=tuple(attempts),
        selected=chosen,
        exhausted=all(p in seen for p in grid),
        timed_out=timed_out,
    )
