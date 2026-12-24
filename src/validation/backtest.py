"""Скользящая проверка на закрытом факте с физическим отсечением будущего."""

from dataclasses import dataclass
from decimal import Decimal, localcontext

from src.analytics.sales_projection import (
    HORIZONS,
    NAMES,
    WEEK,
    Projection,
    _predict,
    select_forecast,
)
from src.integrations.onec.odata import MOSCOW
from src.validation.archive import PERIODS, checksum
from src.validation.collect import END
from src.validation.coverage import mondays
from src.validation.series import HOLDOUT


@dataclass(slots=True)
class Errors:
    n: int = 0
    windows: int = 0
    absolute: Decimal = Decimal(0)
    actual: Decimal = Decimal(0)
    signed: Decimal = Decimal(0)
    volume: Decimal = Decimal(0)
    wins: int = 0

    def add(self, predicted, observed, benchmark=None):
        errors = [p - y for p, y in zip(predicted, observed, strict=True)]
        absolute = sum(map(abs, errors))
        self.n += len(observed)
        self.windows += 1
        self.absolute += absolute
        self.actual += sum(map(abs, observed))
        self.signed += sum(errors)
        self.volume += abs(sum(errors))
        if benchmark is not None:
            self.wins += absolute < benchmark

    def merge(self, other):
        for k in self.__slots__:
            setattr(self, k, getattr(self, k) + getattr(other, k))

    def metrics(self):
        if not self.n:
            return {"n": 0, "windows": 0}
        return {
            "n": self.n,
            "windows": self.windows,
            "mae": self.absolute / self.n,
            "bias": self.signed / self.n,
            "wape": 100 * self.absolute / self.actual if self.actual else None,
            "volume_mae": self.volume / self.windows,
            "win_rate": Decimal(self.wins) / self.windows,
        }


def training(points, day):
    return {d: v for d, v in points.items() if day - 104 * WEEK <= d < day}


def windows(points, horizon, *, test):
    if horizon not in HORIZONS:
        raise ValueError("Недопустимый горизонт")
    for day in mondays():
        if (day >= HOLDOUT) != test or day - WEEK not in points:
            continue
        if day + horizon * WEEK > (END + WEEK // 7 if test else HOLDOUT):
            continue
        observed = tuple(points.get(day + i * WEEK) for i in range(horizon))
        if None not in observed:
            yield day, training(points, day), observed


def methods(history, day, horizon):
    if any(d >= day for d in history):
        raise ValueError("Будущий факт в обучении")
    with localcontext() as ctx:
        ctx.prec = 48
        choice, forecast, _ = select_forecast(history, day, horizon)
        if not choice:
            return {}
        variants = {
            k: v for k in NAMES if (v := _predict(history, day, horizon, k)) is not None
        }
        variants["current"] = tuple(forecast.values())
        if variants[choice] != variants["current"]:
            raise ValueError("Прогноз не совпал с выбранным методом")
        return variants


def leakage(points, day, horizon):
    past = training(points, day)
    full = {k: v for k, v in points.items() if k >= day - 104 * WEEK}
    poisoned = {**full, **{day + i * WEEK: Decimal(9999999) for i in range(horizon)}}
    return (
        select_forecast(full, day, horizon)
        == select_forecast(past, day, horizon)
        == select_forecast(poisoned, day, horizon)
    )


def saved_forecasts(run, series):
    index = {
        checksum(f"{s.channel}/{s.level}/{s.key}/{h}".encode()): s
        for s in series
        for h in HORIZONS
    }
    anchor = next((k for k in PERIODS if k in run.meta["files"]), None)
    if not anchor:
        return {}
    bindings = {
        x["key"]: checksum(x["scope_id"].encode())
        for x in run.read(anchor)["report"]["context"]["bindings"]
        if x["mode"] == "live"
    }
    records = {}
    for source in ("first", "second", "prior"):
        if source not in run.meta["files"]:
            continue
        for row in run.read(source):
            if row["kind"] != "forecast":
                continue
            forecast = Projection.model_validate(row["data"])
            item = index.get(forecast.key)
            channel = forecast.channel
            if channel in ("wb", "ozon", "yandex"):
                required = {"rask-" + channel}
            else:
                required = {"retail-odata", "onec-product-lines"}
                if channel != "retail":
                    required.add("onec-" + channel)
            same = all(
                k in bindings and bindings[k] == row["bindings"].get(k)
                for k in required
            )
            if not same:
                item = None
            stats = Errors()
            if item:
                for day, predicted in forecast.predictions.items():
                    if day + WEEK <= END + WEEK // 7 and day in item.points:
                        stats.add([predicted], [item.points[day]])
            records[forecast.id] = {
                "metrics": stats.metrics(),
                "cutoff": forecast.cutoff,
                "horizon": forecast.horizon,
                "early": forecast.captured.astimezone(MOSCOW).date() < forecast.cutoff,
                "matched_key": bool(item),
                "same_binding": same,
                "closed": stats.n == forecast.horizon,
            }
    return records
