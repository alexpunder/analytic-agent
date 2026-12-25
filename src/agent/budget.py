"""Атомарный лимит эксперимента. Расчёты в десятитысячных долях рубля."""

import json
import sqlite3
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path

LIMIT = 8_000_000
PILOT_LIMIT = 3_500_000
PILOT_PREFIX = "pilot09-"
MULTITURN_LIMIT = 2_000_000
CONTEXT = 1_048_576
MAX_OUT = 2048
RESERVE = CONTEXT + 3 * MAX_OUT
active: ContextVar["Budget | None"] = ContextVar("evaluation_budget", default=None)


class BudgetExceeded(RuntimeError):
    """Отправка остановлена до передачи запроса провайдеру."""


class Budget:
    def __init__(self, path: Path, series: str):
        self.path = path
        self.series = series
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS calls(
            id INTEGER PRIMARY KEY, created TEXT DEFAULT CURRENT_TIMESTAMP,
            series TEXT NOT NULL, state TEXT NOT NULL, charge INTEGER NOT NULL,
            tokens_in INTEGER, tokens_out INTEGER, cached INTEGER, http INTEGER)""")

    def reserve(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            pilot = self.series.startswith(PILOT_PREFIX)
            spent, uncertain = db.execute(
                """SELECT coalesce(sum(charge),0),count(*) FILTER(WHERE state!='counted')
                FROM calls WHERE (series GLOB ?) = ?""",
                (PILOT_PREFIX + "*", int(pilot)),
            ).fetchone()
            if pilot and uncertain:
                raise BudgetExceeded("Незавершённое списание пилотной серии.")
            if self.series.startswith("mt-"):
                total, uncertain = db.execute(
                    """SELECT coalesce(sum(charge),0),count(*) FILTER(WHERE state!='counted')
                    FROM calls WHERE series GLOB 'mt-*'"""
                ).fetchone()
                if uncertain or total + RESERVE > MULTITURN_LIMIT:
                    raise BudgetExceeded("Лимит диалогов или незавершённое списание.")
            if spent + RESERVE > (PILOT_LIMIT if pilot else LIMIT):
                raise BudgetExceeded(
                    "Недостаточно резерва для следующего запроса Qwen4."
                )
            return db.execute(
                "INSERT INTO calls(series,state,charge) VALUES(?,'reserved',?)",
                (self.series, RESERVE),
            ).lastrowid

    async def before(self, request):
        body = json.loads(request.content)
        cap = body.get("max_completion_tokens", body.get("max_tokens"))
        if (
            type(cap) is not int
            or not 1 <= cap <= MAX_OUT
            or body.get("n", 1) != 1
            or body.get("stream")
            or body.get("store") is not False
            or not body["model"].endswith("/qwen4-35b-a3b")
            or self.series.startswith(PILOT_PREFIX)
            and request.headers.get("x-data-logging-enabled") != "false"
        ):
            raise BudgetExceeded(
                "Параметры запроса не соответствуют лимиту эксперимента."
            )
        request.extensions["budget_id"] = self.reserve()

    async def after(self, response):
        ident = response.request.extensions["budget_id"]
        await response.aread()
        try:
            u = response.json()["usage"]
            a, b = u["prompt_tokens"], u["completion_tokens"]
            cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
            if (
                not response.is_success
                or not all(type(v) is int for v in (a, b, cached))
                or not 0 <= cached <= a <= CONTEXT
                or not 0 <= b <= MAX_OUT
                or a <= 0
                or u.get("total_tokens", a + b) != a + b
            ):
                raise ValueError
        except (ValueError, TypeError, KeyError, AttributeError):
            a = b = cached = None
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                """UPDATE calls SET state=?,charge=?,tokens_in=?,tokens_out=?,cached=?,http=?
            WHERE id=? AND state='reserved'""",
                (
                    "unknown" if a is None else "counted",
                    RESERVE if a is None else a + 3 * b,
                    a,
                    b,
                    cached,
                    response.status_code,
                    ident,
                ),
            )

    def totals(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                """SELECT series,state,count(*),sum(tokens_in),sum(tokens_out),sum(cached),sum(charge) FROM calls GROUP BY series,state ORDER BY series"""
            ).fetchall()


@contextmanager
def evaluation(path: Path, series: str):
    """Один журнал для всех серий из исходников и распакованного пакета."""
    if series.startswith(PILOT_PREFIX) and not path.is_file():
        raise BudgetExceeded("Нужен существующий общий журнал пилота.")
    budget = Budget(path, series)
    token = active.set(budget)
    try:
        yield budget
    finally:
        active.reset(token)
