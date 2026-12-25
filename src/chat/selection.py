"""Локальная привязка показанных строк к версии каталога одной беседы."""

import re
from contextvars import ContextVar
from dataclasses import replace

from pydantic import BaseModel, Field, ValidationError

from src.tools.calendar import PeriodIssue


class Choice(BaseModel):
    """Только однозначные ссылки, реально сохранённые в этой беседе."""

    catalog: str | None = None
    rows: list[dict[str, str]] = Field(default_factory=list, max_length=10)
    channel: str | None = None
    forecast: str | None = None
    plan: str | None = None
    scenario: str | None = None
    study_id: str | None = None


def prior_choice(messages, ident):
    """После смены сводки не переносить объекты из другой версии."""
    for msg in reversed(messages):
        if msg.get("failed") or not msg.get("owner_report_id"):
            continue
        if msg["owner_report_id"] != ident:
            break
        if msg.get("selection"):
            try:
                choice = Choice.model_validate(msg["selection"])
            except ValidationError:
                return {}
            return choice.model_dump(exclude_none=True)
    return {}


selection: ContextVar[dict | None] = ContextVar("selection", default=None)


def bind(intent, messages, focus):
    if not focus or intent.period or intent.study_action:
        return intent
    prior = prior_choice(messages, focus[0])
    text = intent.prompt.lower().replace("ё", "е")
    if prior.get("rows") and re.fullmatch(
        r"(?:(?:а|нет|теперь|тогда)[ ,]+)*(?:перв|втор|трет|четверт|пят|шест|седьм|восьм|девят|десят)\w*[.?!]?",
        text,
    ):
        text = text.rstrip(".?!") + " товар"
    revisit = bool(
        prior.get("scenario")
        and not intent.article
        and not intent.channels
        and re.search(
            r"(?:этого|этому|такого|таком|данном|этом) (?:сценари|вариант)|ничего больше не менять|услови\w* (?:те же|не менять)|при таких условиях",
            text,
        )
        and not re.search(r"[+-]?\d+\s*%", text)
    )
    intent = replace(
        intent,
        scenario_id=prior.get("scenario"),
        plan_id=prior.get("plan"),
        revisit_scenario=revisit,
    )
    if intent.subject == "plan" and re.search("сырь|материал|закуп", text):
        return intent
    if revisit:
        if not prior.get("catalog"):
            raise PeriodIssue("Уточните вариант расчёта и товар.")
        return replace(
            intent,
            subject="scenario",
            catalog_id=prior["catalog"],
            actions=("scenario",),
        )
    if (
        prior.get("scenario")
        and prior.get("catalog")
        and not intent.article
        and not intent.channels
        and re.search(
            r"сохранив|оставь|поменяй только|измени только|добавь к сценарию", text
        )
        and re.search(r"\d+\s*(?:%|руб|₽|шт)", text)
    ):
        return replace(
            intent,
            actions=("scenario",),
            subject="scenario",
            catalog_id=prior["catalog"],
            revisit_scenario=False,
        )
    rank = re.search(
        r"\b(перв|втор|трет|четверт|пят(?!ь)|шест|седьм|восьм|девят|десят)\w* (?:позици|товар|строк|мест)|(?:позиц\w+|строк\w+|номер|место)\s*№?\s*(\d+)",
        text,
    )
    ref = re.search(
        r"(?:эт|данн|выбранн|того же)\w* (?:товар|артикул|позици)|\b(?:его|ему|нему|по ней|по нему|для него|у него|у нее|ее|этой позиции)\b",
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
    if rank and len(rows) == 1:
        # После открытия карточки номер относится к последнему рейтингу этой версии.
        for msg in reversed(messages):
            if msg.get("owner_report_id") and msg["owner_report_id"] != focus[0]:
                break
            table = msg.get("selection") or {}
            if len(table.get("rows", ())) > 1:
                if table.get("catalog") == prior.get("catalog") and any(
                    row.get("uid") == rows[0].get("uid") for row in table["rows"]
                ):
                    rows = table["rows"]
                break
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
    if (
        not prior.get("catalog")
        or not row.get("uid")
        or not row.get("channel")
        or not (row.get("article") or row.get("label"))
    ):
        raise PeriodIssue("Откройте карточку товара для уточнения версии.")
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
        subject="product" if intent.subject == "report" else intent.subject,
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


def capture(answer, view, intent, focus, history, messages=()):
    from src.reports.owners.focus import forecast_focus

    if not answer.owner_report_id:
        return
    ident = answer.owner_report_id
    ref = forecast_focus(history, ident)
    local = selection.get() or {}
    if usage := local.pop("study_usage", None):
        before = answer.model_usage or {}
        answer.model_usage = {
            k: before.get(k, 0) + usage.get(k, 0) for k in before.keys() | usage.keys()
        }
    if view and view.facts and not view.show_all and len(local.get("rows", ())) > 1:
        local["rows"] = [
            r
            for r, f in zip(local["rows"], view.facts, strict=False)
            if f.text in answer.content
        ]
    previous = prior_choice(messages, ident) if not intent.period else {}
    if (
        ref
        and not answer.forecast_ref
        and (
            (previous and previous.get("forecast") != ref.id)
            or local.get("rows")
            or intent.article
            or intent.channels
            and set(intent.channels) != {previous.get("channel")}
        )
    ):
        ref = None
        previous.pop("plan", None)
    if (
        (intent.channels and set(intent.channels) != {previous.get("channel")})
        or local.get("rows")
        or intent.article
        and not intent.uid
    ):
        previous = {}
    if local.get("study_id"):
        previous = {}
        ref = None
    else:
        previous.pop("study_id", None)
    answer.selection = {
        **previous,
        **local,
        "report": ident,
        "previous": next((v for v in focus if v != ident), None),
        "comparison": intent.baseline,
        "channel": intent.channel
        or (local.get("rows") or [{}])[0].get("channel")
        or previous.get("channel"),
        "forecast": ref.id if ref else None,
        "plan": (view.plan_id if view else None)
        or (
            previous.get("plan")
            if not ref or ref.id == previous.get("forecast")
            else None
        ),
    }
