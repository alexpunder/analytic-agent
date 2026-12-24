"""Состояние поручения в одном разговоре. История и долговременная память независимы."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.chat.intents import Intent
from src.chat.selection import Choice
from src.reports.owners.summary import ForecastRef
from src.tools.calendar import ResolvedPeriod


class DialogueState(BaseModel):
    """Проверяемая точка продолжения. Идентификаторы принадлежат этой переписке."""

    model_config = ConfigDict(extra="forbid")
    version: Literal[1] = 1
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
    answer.dialogue = DialogueState(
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
        suspended=prior.suspended if prior else (),
    ).model_dump(mode="json")
