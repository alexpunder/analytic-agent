"""Версионированный набор минимальных данных проверки и результатов."""

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from src.reports.owners.periods import report_request

BASE = Path("data/validation")
PERIODS = {
    "w48": ("week", "2026-11-23"),
    "w49": ("week", "2026-11-30"),
    "w50": ("week", "2026-12-07"),
    "w51": ("week", "2026-12-14"),
    "nov": ("month", "2026-11-01"),
    "dec": ("month", "2026-12-01"),
    "h1": ("half_year", "2026-01-01"),
    "h2": ("half_year", "2026-07-01"),
    "y25": ("year", "2025-01-01"),
    "y26": ("year", "2026-01-01"),
}


def request(key):
    kind, start = PERIODS[key]
    return report_request(
        kind, start=date.fromisoformat(start), today=date(2026, 12, 24)
    )


def checksum(data):
    return hashlib.sha256(data).hexdigest()


def encode(data):
    return json.dumps(
        data,
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
        default=str,
        separators=(",", ":"),
    ).encode()


def save(path, data):
    temp = path.with_suffix(".tmp")
    temp.write_bytes(encode(data))
    temp.replace(path)


def compare(key, expected, actual, *, applies=True):
    status = (
        "na"
        if not applies
        else "missing"
        if expected is None or actual is None
        else "match"
        if expected == actual
        else "diff"
    )
    delta = (
        actual - expected
        if status == "diff"
        and isinstance(expected, (Decimal, int))
        and isinstance(actual, (Decimal, int))
        else None
    )
    return {
        "metric": key,
        "status": status,
        "expected": expected,
        "actual": actual,
        "delta": delta,
        "percent": delta * 100 / abs(Decimal(expected))
        if delta is not None and expected
        else None,
    }


@dataclass
class Run:
    folder: Path
    meta: dict

    @classmethod
    def open(cls, name, create=False, root=BASE):
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", name):
            raise ValueError("Недопустимый идентификатор")
        folder = root / name
        path = folder / "manifest.json"
        if create and not path.exists():
            folder.mkdir(parents=True, exist_ok=True)
            version = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], text=True
            ).strip()
            methods = {
                p.name: checksum(p.read_bytes())
                for p in (
                    Path("research/REPORT_METHODOLOGY.md"),
                    Path("src/analytics/sales_projection.py"),
                    Path("src/analytics/production_plan.py"),
                )
            }
            save(
                path,
                {
                    "run": name,
                    "schema": 1,
                    "created": datetime.now(UTC),
                    "revision": version,
                    "methods": methods,
                    "periods": PERIODS,
                    "files": {},
                    "issues": {},
                },
            )
        return cls(folder, json.loads(path.read_bytes()))

    def update(self):
        save(self.folder / "manifest.json", self.meta)

    def issue(self, key, reason):
        if self.meta.get("sealed"):
            raise ValueError("Набор уже закрыт")
        self.meta["issues"][key] = reason
        self.update()

    def put(self, key, data):
        if not re.fullmatch(r"[a-z0-9_-]+", key):
            raise ValueError("Недопустимый ключ входа")
        if key in self.meta["files"] or self.meta.get("sealed"):
            raise ValueError("Вход уже зафиксирован")
        path = self.folder / (key + ".json")
        save(path, data)
        self.meta["files"][key] = {
            "digest": checksum(path.read_bytes()),
            "captured": datetime.now(UTC),
        }
        self.meta["issues"].pop(key, None)
        self.update()

    def read(self, key):
        if not re.fullmatch(r"[a-z0-9_-]+", key):
            raise ValueError("Недопустимый ключ входа")
        record = self.meta["files"][key]
        raw = (self.folder / (key + ".json")).read_bytes()
        if checksum(raw) != record["digest"]:
            raise ValueError(f"Контрольная сумма {key} изменилась")
        return json.loads(raw, parse_float=Decimal)

    def include(self, other, keys=None):
        if self.meta.get("sealed") or self.meta.get("scope") != other.meta.get("scope"):
            raise ValueError("Разные профили или набор закрыт")
        for key, entry in other.meta["files"].items():
            if keys is not None and key not in keys:
                continue
            if not re.fullmatch(r"[a-z0-9_-]+", key):
                raise ValueError("Недопустимый ключ входа")
            if (
                key in self.meta["files"]
                and self.meta["files"][key]["digest"] != entry["digest"]
            ):
                raise ValueError("Две версии входа")
            other.read(key)
            filename = key + ".json"
            (self.folder / filename).write_bytes((other.folder / filename).read_bytes())
            self.meta["files"][key] = entry
        self.meta["issues"].update(
            {k: v for k, v in other.meta["issues"].items() if keys is None or k in keys}
        )
        self.update()

    def import_reports(self, other, keys):
        self.include(other, keys)
        for key in keys:
            if key in other.meta["files"]:
                self.meta.setdefault("source_runs", {})[key] = other.meta["run"]
        self.update()

    def seal(self):
        if self.meta.get("sealed") and self.meta["sealed"] != checksum(
            encode(self.meta["files"])
        ):
            raise ValueError("Состав набора изменился")
        for k in self.meta["files"]:
            self.read(k)
        if not self.meta["files"]:
            raise ValueError("Нет исходных данных")
        self.meta["sealed"] = checksum(encode(self.meta["files"]))
        self.update()

    def result(self, key, data):
        if self.meta.get("sealed") != checksum(encode(self.meta["files"])):
            raise ValueError("Сначала зафиксируйте входы")
        path = self.folder / (key + ".result.json")
        payload = {"inputs": self.meta["sealed"], "data": data}
        digest = checksum(encode(payload))
        if path.exists() and checksum(path.read_bytes()) != digest:
            raise ValueError(
                f"Изменился результат {key}. Сохраните новую версию отдельно."
            )
        proof = path.with_suffix(".sha256")
        if proof.exists() and proof.read_text("ascii") != digest:
            raise ValueError("Нарушена контрольная сумма результата")
        if not path.exists():
            save(path, payload)
        if not proof.exists():
            proof.write_text(digest, encoding="ascii")
        return digest

    def verified(self, key):
        """Проверить привязку результата к текущим входам и его контрольную сумму."""
        path = self.folder / (key + ".result.json")
        raw = path.read_bytes()
        value = json.loads(raw)
        digest = checksum(raw)
        if (
            self.meta.get("sealed") != checksum(encode(self.meta["files"]))
            or value["inputs"] != self.meta["sealed"]
            or path.with_suffix(".sha256").read_text("ascii") != digest
        ):
            raise ValueError("Результат не соответствует зафиксированному набору")
        return value["data"], digest
