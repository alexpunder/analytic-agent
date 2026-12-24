"""Выбор только на ранних датах. Итоговый период не участвует в подборе."""

import json
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from decimal import Decimal
from functools import partial

from src.analytics.forecast_candidates import alternatives
from src.validation.archive import checksum, encode, save
from src.validation.backtest import (
    HORIZONS,
    Errors,
    leakage,
    methods,
    saved_forecasts,
    windows,
)
from src.validation.series import HOLDOUT, WEEK, build_series

CANDIDATES = ("median", "sba", "ses0.1", "ses0.6")


def bucket(s, h):
    return f"{s.channel}/{s.level}/{h}"


def evaluate_chunk(batch, *, policy):
    test = policy is not None
    totals = defaultdict(Errors)
    dates = defaultdict(Decimal)
    evidence = {}
    for s in batch:
        if s.retrospective_only and not test:
            continue
        detail = {}
        for h in HORIZONS:
            group = bucket(s, h)
            stats = Errors()
            for day, history, y in windows(s.points, h, test=test):
                options = methods(history, day, h)
                if not options:
                    continue
                proposed = alternatives(history, day, h, options)
                now = options["current"]
                if not test:
                    for m in CANDIDATES:
                        totals[group, m].add(proposed.get(m, now), y)
                    totals[group, "current"].add(now, y)
                    continue
                benchmark = sum(abs(p - a) for p, a in zip(now, y, strict=True))
                stats.add(now, y)
                totals[group, "segment/" + s.segment(day)].add(now, y)
                for m, guess in options.items():
                    totals[group, m].add(guess, y, benchmark)
                    if m != "current":
                        totals[group, "paired/" + m].add(now, y)
                if group in policy and not s.retrospective_only:
                    guess = proposed.get(policy[group], now)
                    for m, values in (
                        ("challenger", guess),
                        ("current", now),
                        ("last_week", options["last_week"]),
                        ("mean_4", options.get("mean_4", now)),
                    ):
                        totals[group, "gate/" + m].add(values, y, benchmark)
                        dates[group, day, m] += sum(
                            abs(p - a) for p, a in zip(values, y, strict=True)
                        )
            if stats.n:
                detail[str(h)] = stats.metrics()
        if test:
            evidence[s.uid] = {"summary": s.describe(), "metrics": detail}
    return dict(totals), dict(dates), evidence


def aggregate(rows, policy, workers):
    totals = defaultdict(Errors)
    dates = defaultdict(Decimal)
    details = {}
    groups = [rows[i : i + 12] for i in range(0, len(rows), 12)]
    work = partial(evaluate_chunk, policy=policy)
    with ProcessPoolExecutor(max_workers=workers) as pool:
        results = pool.map(work, groups) if workers > 1 else map(work, groups)
        for i, (scores, loss, stats) in enumerate(results):
            for k, v in scores.items():
                totals[k].merge(v)
            for k, v in loss.items():
                dates[k] += v
            details.update(stats)
            if i % 50 == 0:
                print(
                    "Контроль" if policy is not None else "Разработка",
                    i + 1,
                    len(groups),
                    flush=True,
                )
    return totals, dates, details


def nominate(scores):
    policy = {}
    for group, m in sorted(scores):
        if m != "current":
            continue
        candidate = min(
            CANDIDATES,
            key=lambda k: (scores[group, k].absolute, abs(scores[group, k].signed)),
        )
        if scores[group, candidate].absolute < scores[group, m].absolute:
            policy[group] = candidate
    return policy


def decision(group, totals, dates):
    horizon = int(group.split("/")[-1])
    proposed = totals[group, "gate/challenger"]
    refs = ("current", "last_week", "mean_4")
    wins = []
    for day in sorted({d for k, d, _ in dates if k == group}):
        if wins and day < wins[-1] + horizon * WEEK:
            continue
        if all(
            dates[group, day, "challenger"] < dates[group, day, name] for name in refs
        ):
            wins.append(day)
    accepted = len(wins) >= 2 and proposed.n > 0 and proposed.actual > 0
    for name in refs:
        ref = totals[group, "gate/" + name]
        accepted = (
            accepted
            and proposed.n == ref.n
            and proposed.actual == ref.actual
            and proposed.absolute < ref.absolute
            and abs(proposed.signed) <= abs(ref.signed)
        )
    return {"accepted": accepted, "nonoverlapping_wins": wins}


def experiment(run, workers=6):
    series = list(build_series(run))
    if not series:
        raise ValueError("Нет истории")
    lock = run.folder / "selection.json"
    development = [
        type(s)(
            s.channel,
            s.level,
            s.key,
            {d: v for d, v in s.points.items() if d < HOLDOUT},
            s.retrospective_only,
        )
        for s in series
    ]
    version = checksum(
        encode(
            [
                (s.uid, sorted(s.points.items()), s.retrospective_only)
                for s in development
            ]
        )
    )
    if lock.exists():
        frozen = json.loads(lock.read_bytes())
        if version != frozen["input"]:
            raise ValueError("Изменились данные разработки")
    else:
        scores, _, _ = aggregate(development, None, workers)
        frozen = {
            "input": version,
            "policy": nominate(scores),
            "scores": {g + "/" + m: v.metrics() for (g, m), v in scores.items()},
        }
        save(lock, frozen)
    policy = frozen["policy"]
    scores, dates, details = aggregate(series, policy, workers)
    verdict = {k: decision(k, scores, dates) for k in sorted(policy)}
    leak = {}
    for s in series:
        if s.level == "channel":
            for h in HORIZONS:
                day = next((d for d, _, _ in windows(s.points, h, test=True)), None)
                if day:
                    leak[bucket(s, h)] = leakage(s.points, day, h)
    if not all(leak.values()):
        raise ValueError("Будущий факт повлиял на выбор метода")
    return {
        "selection": checksum(lock.read_bytes()),
        "nominated": policy,
        "verdict": verdict,
        "leakage": leak,
        "scores": {g + "/" + m: v.metrics() for (g, m), v in scores.items()},
        "series": details,
        "saved": saved_forecasts(run, series),
    }
