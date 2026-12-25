"""Закрепить перспективный прогноз на полном локальном срезе. Без сети и обновления прошлых прогнозов."""

import argparse
from datetime import date, datetime, timedelta

from src.analytics.sales_projection import WEEK, select_forecast
from src.core.config import MOSCOW
from src.validation.archive import Run, checksum, encode
from src.validation.collect import END
from src.validation.series import build_series


def freeze(run, start):
    """Закрепить 1 и 4 недели до их наступления с отдельной неделей упреждения."""
    now = datetime.now(MOSCOW)
    cutoff = END + timedelta(days=1)
    if start.weekday() or start <= now.date() or not cutoff <= start <= cutoff + WEEK:
        raise ValueError("Нужен будущий понедельник в пределах недели от конца данных")
    run.verified("coverage")
    output = run.folder.parent.parent / "decision-pilot" / run.meta["run"]
    output.mkdir(exist_ok=True, parents=True)
    file = output / f"forward-{start}.json"
    if file.exists():
        raise ValueError("Прогноз уже зафиксирован")
    rows = {}
    for s in build_series(run):
        if s.retrospective_only:
            continue
        training = {
            d: v for d, v in s.points.items() if cutoff - 104 * WEEK <= d < cutoff
        }
        method, values, _ = select_forecast(training, cutoff, 8)
        if method:
            rows[s.uid] = {
                "method": method,
                "channel": s.channel,
                "level": s.level,
                "units": [values[start + i * WEEK] for i in range(4)],
            }
    done = datetime.now(MOSCOW)
    if not rows or done.date() >= start:
        raise ValueError("Нельзя задним числом фиксировать прогноз")
    payload = encode(
        {
            "version": "prospective-8w-slice-v1",
            "inputs": run.meta["sealed"],
            "captured": done,
            "history_end": END,
            "target": start,
            "horizons": [1, 4],
            "rows": rows,
        }
    )
    with file.open("xb") as f:
        f.write(payload)
    with file.with_suffix(".sha256").open("x", encoding="ascii") as f:
        f.write(checksum(payload))
    print(len(rows), checksum(payload))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    parser.add_argument("start", type=date.fromisoformat)
    args = parser.parse_args()
    freeze(Run.open(args.archive), args.start)
