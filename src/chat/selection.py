"""Локальная привязка показанных строк к версии каталога одной беседы."""

import re
from contextvars import ContextVar
from dataclasses import replace

from src.tools.calendar import PeriodIssue

selection: ContextVar[dict | None] = ContextVar("selection", default=None)


def bind(intent, messages, focus):
    if not focus or intent.period:
        return intent
    prior = next(
        (
            m.get("selection", {})
            for m in reversed(messages)
            if m.get("owner_report_id") == focus[0]
            and not m.get("failed")
            and "selection" in m
        ),
        {},
    )
    scenario_id = next(
        (
            m["selection"]["scenario"]
            for m in reversed(messages)
            if m.get("owner_report_id") == focus[0]
            and m.get("selection", {}).get("scenario")
        ),
        None,
    )
    intent = replace(intent, scenario_id=scenario_id)
    text = intent.prompt.lower().replace("ё", "е")
    rank = re.search(
        r"\b(перв|втор|трет|четверт|пят(?!ь)|шест|седьм|восьм|девят|десят)\w* (?:позици|товар|строк|мест)|(?:позиц\w+|строк\w+|номер|место)\s*№?\s*(\d+)",
        text,
    )
    ref = re.search(
        r"(?:эт|данн|выбранн|того же)\w* (?:товар|артикул|позици)|\b(?:его|ему|нему|по ней|по нему|для него)\b",
        text,
    )
    if not rank and not ref:
        if not intent.channels and re.search(r"(?:тому же|этому|этого) канал", text):
            if not prior.get("channel"):
                raise PeriodIssue("Уточните канал.")
            return replace(intent, channels=(prior["channel"],))
        return intent
    if intent.article:
        return intent
    rows = prior.get("rows", [])
    index = (
        int(rank[2])
        if rank and rank[2]
        else "перв втор трет четверт пят шест седьм восьм девят десят".split().index(
            rank[1]
        )
        + 1
        if rank
        else 1
    )
    if not (1 <= index <= len(rows)) or (len(rows) > 1 and not rank):
        if (
            ref
            and not rank
            and not rows
            and "товар" not in text
            and "артикул" not in text
        ):
            return intent
        raise PeriodIssue(
            "Уточните номер из последней таблицы или точный артикул и канал."
        )
    row = rows[index - 1]
    if intent.channel and intent.channel != row["channel"]:
        raise PeriodIssue(
            "Указанный канал не совпадает с выбранной строкой. Назовите артикул."
        )
    return replace(
        intent,
        article=row["article"] or row["label"],
        channels=(row["channel"],),
        catalog_id=prior["catalog"],
        uid=row["uid"],
    )


def remember(catalog, rows):
    state = selection.get()
    if state is not None:
        state.update(
            catalog=catalog.id,
            rows=[
                {
                    "uid": r.uid,
                    "article": r.article,
                    "label": r.label,
                    "channel": str(r.channel),
                }
                for r in rows[:10]
            ],
        )


def capture(answer, view, intent, focus, history):
    from src.reports.owners.focus import forecast_focus

    if not answer.owner_report_id:
        return
    ident = answer.owner_report_id
    ref = forecast_focus(history, ident)
    local = selection.get() or {}
    if view and view.facts and not view.show_all and len(local.get("rows", ())) > 1:
        local["rows"] = [
            r
            for r, f in zip(local["rows"], view.facts, strict=False)
            if f.text in answer.content
        ]
    answer.selection = {
        **local,
        "report": ident,
        "previous": next((v for v in focus if v != ident), None),
        "comparison": intent.baseline,
        "channel": intent.channel,
        "forecast": ref.id if ref else None,
        "plan": view.plan_id if view else None,
    }
