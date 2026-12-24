"""Публикация резюме только по готовым фактам отчёта."""

import re

from pydantic import ValidationError
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolReturnPart

from src.agent.grounding import OWNER_TOOLS, GroundedAnswer
from src.reports.owners.discussion import DISCUSSION_TOOL
from src.reports.owners.models import InsightSelection, MonthPeriod
from src.reports.owners.summary import OwnerReportView

POLICY = "owners-grounded-v1"
_JSON_BLOCK = re.compile(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", re.DOTALL | re.I)


def is_owner_request(prompt: str) -> bool:
    """Распознать явный запрос отчёта руководителя до вывода текста модели."""
    return bool(
        re.search(r"отч[её]т|сводк", prompt, re.IGNORECASE)
        and re.search(
            r"руководител|владельц|\bлпр\b|управленческ|собственник",
            prompt,
            re.IGNORECASE,
        )
    )


def owner_parts(messages: list[ModelMessage]) -> list[ToolReturnPart]:
    """Вернуть фактические ответы инструментов отчёта из сообщений."""
    from src.tools.analysis import TITLES

    return [
        part
        for message in messages
        for part in message.parts
        if isinstance(part, ToolReturnPart)
        and (
            part.tool_name in TITLES
            or part.tool_name in OWNER_TOOLS
            or part.tool_name
            in {DISCUSSION_TOOL, "analyze_products", "compare_revenue", "plan_products"}
        )
    ]


def has_owner_context(messages: list[ModelMessage]) -> bool:
    """Удержать режим проверки после выхода инструментов из окна контекста."""
    return bool(owner_parts(messages)) or any(
        isinstance(m, ModelResponse)
        and (m.metadata or {}).get("owner_grounding_policy") == POLICY
        for m in messages
    )


def _literal(text: str) -> str:
    text = " ".join(text.split())
    return re.sub(r"([\\`*_{}\[\]<>|])", r"\\\1", text)


def valid_choice(view, draft, *, allow_empty=False):
    clean = draft.strip()
    fenced = _JSON_BLOCK.fullmatch(clean)
    try:
        ids = InsightSelection.model_validate_json(
            fenced[1] if fenced else clean
        ).fact_ids
    except ValueError:
        return False
    return (
        (bool(ids) or allow_empty)
        and len(ids) <= 3
        and set(ids) <= {f.id for f in view.facts}
    )


def owner_answer(
    messages: list[ModelMessage],
    draft: str,
    *,
    enabled: bool,
    model_failed: bool = False,
    discussion: bool = False,
) -> tuple[GroundedAnswer, str | None]:
    """Принять только выбор fact IDs. Для неверного черновика вывести шаблон."""
    parts = owner_parts(messages)
    view = None
    if parts:
        content = parts[-1].content
        try:
            view = (
                OwnerReportView.model_validate_json(content)
                if isinstance(content, str)
                else OwnerReportView.model_validate(content)
            )
        except ValidationError:
            pass
    if view is None or view.run is None:
        if view and view.notice:
            text = view.notice
        elif not enabled:
            text = "Отчёты руководителя недоступны в текущей конфигурации."
        elif model_failed:
            text = "Модель остановилась до подтверждения запуска отчёта."
        else:
            text = "За какой период нужна сводка?"
        return GroundedAnswer(text, "unconfirmed", 0, POLICY), None
    run = view.run
    if run.status != "ready":
        text = (
            "Отчёт ещё собирается."
            if run.status in {"running", "pending"}
            else "Сборка отчёта завершилась с ошибкой."
        )
        return GroundedAnswer(
            f"{text} ID: `{run.id}`.", "source_based", 0, POLICY
        ), run.id

    facts = {fact.id: fact for fact in view.facts}
    try:
        clean = draft.strip()
        fenced = _JSON_BLOCK.fullmatch(clean)
        choice = InsightSelection.model_validate_json(fenced[1] if fenced else clean)
        ids = choice.fact_ids
        if len(ids) > 3 or (not ids and not discussion) or not set(ids) <= facts.keys():
            raise ValueError("Недопустимый выбор фактов")
        limit = ""
    except ValueError:
        ids = ()
        limit = (
            ""
            if discussion
            else "\n\nВыбор показателей не подтверждён. Уточните показатель и разрез."
        )
    if view.forecast_ref and facts:
        ids = tuple(dict.fromkeys([next(iter(facts)), *ids]))
        limit = ""
    if view.show_all:
        ids = tuple(facts)
        limit = ""
    period = f"{run.period.start:%d.%m.%Y}–{run.period.end:%d.%m.%Y}"
    completeness = {
        "complete": "",
        "partial": " Данные частичные.",
        "unavailable": " Данные недоступны.",
    }
    label = {
        "live": "Пилотный отчёт по рознице 1С",
        "mock": "Демонстрационный отчёт",
        "hybrid": (
            {"month": "Месячный", "half_year": "Полугодовой", "year": "Годовой"}[
                run.period.kind
            ]
            + " отчёт по подключённым источникам"
        )
        if isinstance(run.period, MonthPeriod)
        else "Недельный отчёт по подключённым источникам",
    }[run.mode]
    state = completeness[run.data_status]
    if (
        run.mode == "hybrid"
        and run.data_status == "partial"
        and view.notice
        and view.notice.startswith("Выручка за ")
    ):
        state = ""
    if isinstance(run.period, MonthPeriod) and run.period.partial:
        state = " Календарный период ещё не закрыт." + state
    text = f"{label} за **{period}**, версия {run.revision}.{state} ID: `{run.id}`."
    if run.mode == "live":
        text += " Рабочие данные, бизнес-приёмка ожидается."
    if ids:
        text += "\n\n" + "\n".join(f"- {_literal(facts[id_].text)}" for id_ in ids)
    if ids and view.notice:
        text += "\n\n" + _literal(view.notice)
    elif not ids and (discussion or view.notice):
        text += "\n\n" + _literal(
            view.notice or "В этом снимке не удалось подтвердить ответ на вопрос."
        )
    return GroundedAnswer(
        text + limit, "grounded" if ids else "source_based", len(ids), POLICY
    ), run.id
