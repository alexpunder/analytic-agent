"""Сверка разных форм РАСК. Отдельно проверяются версия каталога и весь канал."""

from decimal import Decimal

from src.validation.archive import compare
from src.validation.coverage import MARKETS, weekly


def total(rows, field):
    if rows and all(r.get(field) is not None for r in rows):
        return sum(Decimal(r[field]) for r in rows)
    return None


def catalog_deltas(left, right):
    if left["period"] != right["period"]:
        raise ValueError("Разные периоды")
    result = {}
    for channel in (*MARKETS, "retail", "online", "wholesale", "golden_apple"):
        entries = []
        for snap in (left, right):
            rows = [r for r in snap["data"]["rows"] if r["channel"] == channel]
            index = {
                x["key"]: [x["revenue"], x["units"]]
                for x in rows
                if not x["key"].startswith("unassigned/")
            }
            entries.append((index, rows))
        (a, old), (b, new) = entries
        key = "rask-" + channel
        result[channel] = {
            "same_binding": left["bindings"].get(key) == right["bindings"].get(key)
            if channel in MARKETS
            else None,
            "added": sorted(b.keys() - a.keys()),
            "lost": sorted(a.keys() - b.keys()),
            "modified": sorted(k for k in a.keys() & b.keys() if a[k] != b[k]),
            "checks": [
                compare(f, total(old, f), total(new, f)) for f in ("units", "revenue")
            ],
        }
    return {
        "versions": [[s["captured"], s["policy"]] for s in (left, right)],
        "channels": result,
    }


def reconcile(rows, expected):
    return [
        compare(key, expected.get(key), total(rows, field))
        for key, field in (("realized_units", "units"), ("revenue", "revenue"))
    ]


def markets(run):
    result = {}
    files = run.meta["files"]
    if {"first", "second"} <= files.keys():
        versions = [
            [x for x in run.read(key) if x["kind"] == "catalog"]
            for key in ("first", "second")
        ]
        if all(versions):
            result["catalog_changes"] = catalog_deltas(*(v[-1] for v in versions))
    sheets = run.read("sheets") if "sheets" in files else {}
    for market in MARKETS:
        checks = []
        api = run.read("rask-" + market) if "rask-" + market in files else {}
        for metric in ("revenue", "realized_units"):
            actual = {
                str(day): sum(map(Decimal, v)) for day, v in weekly(api, metric).items()
            }
            for day, row in sheets.get(market, {}).items():
                checks.append(
                    compare(
                        day + "/" + metric,
                        Decimal(row[metric]) if row[metric] is not None else None,
                        actual.get(day),
                    )
                )
        result[market] = checks
    return result


def splits(run, market, expected):
    keys = [f"split-{market}-2026-11-{n}" for n in ("01", "16")]
    if all(k in run.meta["files"] for k in keys):
        return reconcile([x for k in keys for x in run.read(k)["products"]], expected)
    return reconcile([], expected)
