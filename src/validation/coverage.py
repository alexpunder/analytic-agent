"""Карта полностью прочитанных интервалов. Отсутствие наблюдений не означает ноль."""

from datetime import date, timedelta

from src.validation.collect import END, START

DAY = timedelta(days=1)
WEEK = 7 * DAY
MARKETS = ("wb", "ozon", "yandex")
DIRECT = ("retail", "online", "wholesale", "golden_apple")


def mondays(start=START, end=END):
    while start + 6 * DAY <= end:
        yield start
        start += WEEK


def weekly(parts, metric):
    result = {}
    for start in mondays():
        day = start
        stop = start + WEEK
        acc = []
        while day < stop:
            piece = parts.get(str(day))
            if not piece:
                break
            last = date.fromisoformat(piece[0])
            value = piece[1].get(metric)
            if value is None or last >= stop or last < day:
                break
            acc.append(value)
            day = last + DAY
        if day == stop and sum(str(start) <= x < str(stop) for x in parts) == len(acc):
            result[start] = acc
    return result


def coverage(run):
    result = {}
    for market in MARKETS:
        key = "rask-" + market
        parts = run.read(key) if key in run.meta["files"] else {}
        known = weekly(parts, "realized_units")
        result[market] = {str(a): a in known for a in mondays()}
    days = set()
    activity = {c: set() for c in DIRECT}
    for key in run.meta["files"]:
        if not key.startswith("onec-"):
            continue
        block = run.read(key)
        day = date.fromisoformat(block["start"])
        while str(day) <= block["end"]:
            days.add(day)
            day += DAY
        for line in block["sales"]:
            if line["kind"] == "Запас" and line["units"] is not None:
                activity[line["channel"]].update(
                    map(date.fromisoformat, line["daily_units"])
                )
    for channel, active in activity.items():
        result[channel] = {
            str(a): all(a + i * DAY in days for i in range(7))
            and any(a + i * DAY in active for i in range(7))
            for a in mondays()
        }
    return result
