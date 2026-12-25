"""Единый безопасный вход платных испытаний. Выключен без флага --paid."""

import json
import re
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

from scripts.agent_baseline import JOURNAL, ROOT, Measure
from src.agent.budget import PILOT_PREFIX, BudgetExceeded, active, evaluation
from src.agent.yandex import YandexConfigurationError, YandexSettings, require_ai_studio

BASE = ROOT / "data" / "agent-review"


@contextmanager
def session(name, paid=False, *, aggregate_only=False):
    """Ограничить транспорт в рамках одной новой серии независимо от имени прогона."""
    if not re.fullmatch("[a-z0-9-]{1,58}", name):
        raise ValueError("Недопустимое имя серии")
    name = PILOT_PREFIX + name
    folder = BASE / name
    with ExitStack() as stack:
        meter = None
        if paid:
            YandexSettings().credentials()
            meter = Measure(stack.enter_context(evaluation(JOURNAL, name)))
            if meter.usage()["http"]:
                raise ValueError("Эта серия уже запускалась")
            stack.enter_context(
                patch(
                    "src.reports.decisions.proposal_source_allowed", return_value=True
                )
            )
        calls = []

        async def guard(req):
            await require_ai_studio(req)
            if not paid or active.get() is not meter.budget:
                raise BudgetExceeded("Внешние запросы запрещены")
            body = json.loads(req.content)
            if aggregate_only:
                from scripts.pilot09.guard import require_aggregate

                require_aggregate(body)
            schema = (body.get("response_format") or {}).get("json_schema") or {}
            calls.append(schema.get("name", "agent"))

        stack.enter_context(patch("src.agent.yandex.require_ai_studio", guard))
        if not paid:
            for target in (
                "src.llm.yandex_provider",
                "src.chat.decision.propose",
                "src.agent.strategy_search.yandex_provider",
            ):
                stack.enter_context(
                    patch(target, side_effect=YandexConfigurationError("offline"))
                )
        folder.mkdir(parents=True, exist_ok=False)

        def read():
            amount = (
                meter.usage()
                if meter
                else {
                    "http": 0,
                    "input": 0,
                    "output": 0,
                    "cached": 0,
                    "charge": 0,
                    "uncertain": False,
                }
            )
            if amount["uncertain"] or len(calls) != amount["http"]:
                raise BudgetExceeded("Проверьте журнал и оставшийся резерв")
            amount["routes"] = list(calls)
            calls.clear()
            return amount

        yield folder, read
