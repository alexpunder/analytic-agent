"""Состояние поручения в одном разговоре. История и долговременная память независимы."""

import re
from contextvars import ContextVar
from dataclasses import replace
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.chat.intents import Intent
from src.chat.selection import Choice
from src.reports.owners.summary import ForecastRef
from src.tools.calendar import ResolvedPeriod


class ResearchSession(BaseModel):
    """Цепочка подтверждённых шагов одного диалога. Содержимое хранится в самих версиях."""

    model_config = ConfigDict(extra="forbid")
    root: str
    parent: str | None = None
    revision: int = 1
    objective: str
    report: str
    catalog: str | None = None
    scenario: str | None = None
    steps: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()


class DialogueState(BaseModel):
    """Проверяемая точка продолжения. Идентификаторы принадлежат этой переписке."""

    model_config = ConfigDict(extra="forbid")
    version: Literal[1] = 1
    research: ResearchSession | None = None
    goal_id: str
    task: Intent
    report: str | None = None
    period: ResolvedPeriod | None = None
    choice: Choice = Field(default_factory=Choice)
    forecast: ForecastRef | None = None
    pending: (
        Literal[
            "period",
            "object",
            "channel",
            "horizon",
            "metric",
            "baseline",
            "row",
            "retry",
        ]
        | None
    ) = None
    inherited: tuple[str, ...] = ()
    suspended: tuple[str, ...] = Field(default=(), max_length=8)
    steps: tuple[str, ...] = Field(default=(), max_length=8)
    completed: int = Field(default=0, ge=0, le=8)


recalled: ContextVar[DialogueState | None] = ContextVar("recalled_topic", default=None)


def focus_for(history):
    """Вернуть версии для текущего хода без переписывания полной истории."""
    from src.reports.owners.focus import forecast_focus, report_focus

    active = recalled.get()
    if active and active.report:
        return tuple(dict.fromkeys((active.report, *report_focus(history))))[
            :2
        ], active.forecast
    focus = report_focus(history)
    return focus, forecast_focus(history, focus[0]) if focus else None


def topic(messages, prompt):
    """Явный возврат по теме использует ссылку на сообщение этого чата."""
    from src.tools.calendar import PeriodIssue

    s = prompt.casefold().replace("ё", "е")
    if not re.search(r"\b(?:вернемся|вернись|возвращаемся|продолжим|продолжи)\b", s):
        return None
    key = next(
        (
            k
            for k, p in [
                ("forecast", "прогноз"),
                ("plan", "сырь|план.*выпуск"),
                ("product", "товар|ассортимент|рейтинг"),
                ("revenue_comparison", "сравн.*(?:выручк|оборот)"),
                ("channels", "канал"),
                ("scenario", "сценари|исследован|вариант|стратег"),
                ("report", "сводк|отчет"),
                ("pending", "предыдущ.*(?:вопрос|задач|поручен)"),
            ]
            if re.search(p, s)
        ),
        None,
    )
    if not key:
        return None
    for msg in reversed(messages):
        if msg.get("cancelled"):
            break
        if not (item := restore([msg])):
            continue
        if key == "pending" and item.pending:
            return item
        if item.pending or not item.report or msg.get("owner_report_id") != item.report:
            continue
        if key == "forecast" and item.forecast and "analyze_products" in item.steps:
            return item
        if (
            key == "revenue_comparison"
            and item.task.metrics == ("revenue",)
            and ("compare" in item.task.actions or item.task.baseline != "previous")
            and set(item.steps).intersection({"measure_performance", "compare_revenue"})
        ):
            return item
        if key == "channels" and "compare_revenue" in item.steps:
            return item
        if key == "plan" and item.choice.plan:
            return item
        if key in ("product", "report", "scenario") and item.task.subject == key:
            return item
    raise PeriodIssue("В этом диалоге нет подходящей задачи. Уточните период и объект.")


def return_to(task, item):
    """Возобновить чтение. Возврат не разрешает сбор новой версии или отправку."""
    old = item.task
    if item.choice.study_id and item.choice.catalog and old.study_action:
        return replace(
            task,
            actions=("scenario",),
            subject="scenario",
            catalog_id=item.choice.catalog,
            study_id=item.choice.study_id,
            study_action="explain_decision",
            drill=None,
        )
    if item.choice.scenario and item.choice.catalog and old.subject == "scenario":
        return replace(
            old,
            period=None,
            actions=("scenario",),
            subject="scenario",
            prompt=task.prompt,
            catalog_id=item.choice.catalog,
            scenario_id=item.choice.scenario,
            revisit_scenario=True,
            delivery="text",
            pdf=False,
            resume_after=(),
            proposed=(),
        )
    if item.forecast and "прогноз" in task.prompt.lower():
        return replace(
            old,
            period=None,
            prompt=task.prompt + " · объясни последний прогноз",
            actions=("forecast",),
            subject="forecast",
            plan_id=None,
            reference=None,
            resume_after=(),
            proposed=(),
        )
    if "сравн" in task.prompt.casefold() and old.metrics == ("revenue",):
        return replace(
            old,
            period=None,
            actions=("compare",),
            delivery="text",
            pdf=False,
            resume_after=(),
            proposed=(),
        )
    if "compare_revenue" in item.steps:
        return replace(
            old,
            period=None,
            actions=("compare",),
            prompt="Вклад каналов в изменение выручки",
            subject="report",
            metrics=("revenue",),
            channels=(),
            channel_contribution=True,
            drill=None,
            article="",
            uid=None,
            proposed=(),
            resume_after=(),
        )
    return replace(
        old,
        period=None,
        actions=tuple(x for x in old.actions if x != "refresh"),
        delivery="text",
        pdf=False,
        resume_after=(),
    )


def restore(messages):
    """Взять последнюю надёжную точку. Повреждённую или новую схему не угадывать."""
    for item in reversed(messages):
        if item.get("role") != "assistant" or item.get("failed"):
            continue
        if data := item.get("dialogue"):
            try:
                return DialogueState.model_validate(data)
            except ValidationError:
                return None
        if item.get("owner_report_id") or item.get("cancelled"):
            break
    return None


def observed_steps(answer, task):
    """Также учитывать операции Qwen, факты которых действительно видит пользователь."""
    if not getattr(answer, "execution", None) and answer.owner_report_id:
        steps = tuple(
            dict.fromkeys(
                r["tool"]
                for r in answer.evidence
                if r.get("refs") and r.get("report") == answer.owner_report_id
            )
        )
        if steps and len(steps) <= 8:
            answer.execution = {"steps": list(steps), "completed": len(steps)}
            if "compare_revenue" in steps and not task.metrics:
                task = replace(
                    task,
                    metrics=("revenue",),
                    actions=tuple(dict.fromkeys((*task.actions, "compare"))),
                )
    return task


def checkpoint(
    messages, answer, task, view, *, inherited=(), pending=None, previous=None
):
    """Сохранить параметры только после сверки версии ответа и выбранных объектов."""
    if answer.failed or task is None:
        return
    if answer.period_question_id:
        pending = "period"
    if not pending and not answer.owner_report_id:
        return
    prior = previous or restore(messages)
    report = answer.owner_report_id or (
        prior.report if prior and not task.period else None
    )
    same = prior and report and report == prior.report
    period = task.period or (prior.period if same else None)
    if period and view and view.run and not period.matches(view.run.period):
        period = None
    choice = Choice.model_validate(getattr(answer, "selection", {}) or {})
    plan = getattr(answer, "execution", {})
    if not pending and plan and plan["completed"] < len(plan["steps"]):
        pending = "retry"
    recent = next((msg for msg in reversed(messages) if msg.get("dialogue")), None)
    paused = prior.suspended if prior else ()
    if recent and not inherited:
        paused = tuple(dict.fromkeys((recent["id"], *paused)))[:8]
    research = None
    if report and not pending and plan.get("completed"):
        continuation = (
            same
            and prior.research
            and (
                inherited
                or task.study_id
                or task.scenario_id
                or task.plan_id
                or task.uid
            )
        )
        parent = prior.research if continuation else None
        research = ResearchSession(
            root=parent.root if parent else answer.id,
            parent=next(
                (
                    msg["id"]
                    for msg in reversed(messages)
                    if msg.get("dialogue", {}).get("research")
                    == parent.model_dump(mode="json")
                ),
                None,
            )
            if parent
            else None,
            revision=parent.revision + 1 if parent else 1,
            objective=parent.objective if parent else task.prompt,
            report=report,
            catalog=choice.catalog,
            scenario=choice.scenario,
            steps=tuple(plan["steps"][: plan["completed"]]),
            limitations=tuple(answer.warnings),
        )
    answer.dialogue = DialogueState(
        research=research,
        goal_id=prior.goal_id if prior and inherited else messages[-1]["id"],
        task=task,
        period=period,
        report=report,
        choice=choice,
        pending=pending,
        steps=tuple(plan.get("steps", ())),
        completed=plan.get("completed", 0),
        inherited=inherited,
        forecast=answer.forecast_ref
        or (
            prior.forecast
            if same
            and choice.forecast
            and prior.forecast
            and prior.forecast.id == choice.forecast
            else None
        ),
        suspended=paused,
    ).model_dump(mode="json")
