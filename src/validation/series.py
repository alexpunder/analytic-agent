"""Недельные ряды реализации в штуках для проверки рабочего прогноза."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from src.validation.archive import checksum
from src.validation.collect import END
from src.validation.coverage import DAY, MARKETS, WEEK, coverage, weekly

HOLDOUT = date(2025, 12, 22)
ZERO = Decimal(0)


@dataclass
class Series:
    channel: str
    level: str
    key: str
    points: dict[date, Decimal]
    retrospective_only: bool = False

    @property
    def uid(self):
        return checksum(f"{self.channel}/{self.level}/{self.key}".encode())

    def segment(self, cutoff):
        recent = []
        for i in range(1, 105):
            day = cutoff - i * WEEK
            if day not in self.points:
                break
            recent.append(self.points[day])
        return classify(recent)

    def describe(self):
        if not self.points:
            return {"observed": 0, "type": "empty"}
        last = max(self.points)
        first = min(self.points)
        sample = list(self.points.values())
        mean = sum(map(abs, sample)) / len(sample)
        return {
            "observed": len(sample),
            "start": first,
            "end": last,
            "zeros": sample.count(0),
            "negative": sum(v < 0 for v in sample),
            "gaps": (last - first) // WEEK + 1 - len(sample),
            "type": self.segment(END + DAY),
            "large_spikes": [
                str(d) for d, v in self.points.items() if mean and v > 5 * mean
            ],
            "historical_frame": not self.retrospective_only,
        }


def classify(recent):
    """Диагностика, не вывод о причинах спроса. На входе сначала последняя неделя."""
    if len(recent) < 8:
        return "short"
    if 3 * recent.count(0) >= len(recent):
        return "intermittent"
    if len(recent) >= 78:
        a, b = recent[:-52], recent[52:]
        baseline = sum(abs(x) for x in a)
        diff = sum(abs(x - y) for x, y in zip(a, b, strict=True))
        mean = sum(a) / len(a)
        flat = sum(abs(x - mean) for x in a)
        if baseline and flat and diff < flat:
            return "seasonal"
    return "regular"


def build_series(run):
    active = coverage(run)
    grouped = defaultdict(lambda: defaultdict(Decimal))
    for k in sorted(run.meta["files"]):
        if k.startswith("onec-"):
            for row in run.read(k)["sales"]:
                if row["kind"] != "Запас" or row["units"] is None:
                    continue
                ch = row["channel"]
                for day, qty in row["daily_units"].items():
                    d = date.fromisoformat(day)
                    monday = date.fromordinal(d.toordinal() - d.weekday())
                    if not active[ch].get(str(monday)):
                        continue
                    for level, identifier in (
                        ("product", row["item"]),
                        ("channel", "*"),
                        ("group", row["group"]),
                    ):
                        if identifier:
                            grouped[ch, level, identifier][monday] += Decimal(qty)
    for (channel, level, key), observed in sorted(grouped.items()):
        start = min(observed)
        points = {
            date.fromisoformat(d): observed.get(date.fromisoformat(d), ZERO)
            for d, valid in active[channel].items()
            if valid and d >= str(start)
        }
        yield Series(channel, level, key, points)
    for key in sorted(run.meta["files"]):
        if key in {"rask-" + m for m in MARKETS}:
            ch = key[5:]
            parts = run.read(key)
            yield Series(ch, "channel", "*", net(parts))
        elif key.startswith("sample-"):
            row = run.read(key)
            yield Series(
                row["channel"],
                row["level"],
                row["selector"],
                net(row["parts"]),
                not row["historical_frame"],
            )


def net(parts):
    return {
        d: sum(map(Decimal, seq), ZERO)
        for d, seq in weekly(parts, "realized_units").items()
    }
