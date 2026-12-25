"""Внешний контур архива. Разрешены только обезличенные численные итоги поиска."""

import json
from decimal import Decimal

from src.agent.budget import BudgetExceeded


def require_aggregate(body):
    """Отклонить любой другой формат, имена и текст в результатах до отправки."""
    try:
        if (
            set(body["response_format"]) != {"type", "json_schema"}
            or body["response_format"]["type"] != "json_schema"
        ):
            raise ValueError
        schema = body["response_format"]["json_schema"]
        msgs = body["messages"]
        if (
            set(body)
            - {
                "model",
                "store",
                "temperature",
                "max_completion_tokens",
                "response_format",
                "messages",
            }
            or set(schema) != {"name", "strict", "schema"}
            or schema["strict"] is not True
            or schema["name"] != "propose_policy"
            or len(msgs) != 2
            or body.get("tools")
            or msgs[0]["role"] != "system"
            or msgs[1]["role"] != "user"
        ):
            raise ValueError
        from src.agent.strategy_search import POLICY_INSTRUCTION, Proposal

        if (
            msgs[0]["content"] != POLICY_INSTRUCTION
            or schema["schema"] != Proposal.model_json_schema()
        ):
            raise ValueError
        if any(set(m) != {"role", "content"} for m in msgs):
            raise ValueError
        data = json.loads(msgs[1]["content"])
        fields = {"goal", "min_margin", "max_inventory", "max_shortage", "attempts"}
        if (
            set(data) != fields
            or data["goal"] not in ("margin", "stock", "shortage", "tradeoffs")
            or any(data[k] is not None for k in fields - {"goal", "attempts"})
        ):
            raise ValueError
        if not 1 <= len(data["attempts"]) <= 5:
            raise ValueError
        for item in data["attempts"]:
            keys = {"allocation", "output_pct", "reserve_weeks"}
            numbers = {"margin", "known_cost", "shortage", "inventory"}
            if (
                set(item) != keys | numbers | {"rejected"}
                or item["rejected"] is not None
            ):
                raise ValueError
            Proposal.model_validate({k: item[k] for k in keys})
            for k in numbers:
                v = item[k]
                if v is None and k == "margin":
                    continue
                if (
                    not isinstance(v, (str, int))
                    or len(str(v)) > 40
                    or not Decimal(v).is_finite()
                ):
                    raise ValueError
    except (ValueError, TypeError, KeyError, IndexError, ArithmeticError) as exc:
        raise BudgetExceeded("Внешняя передача архивной записи запрещена") from exc
