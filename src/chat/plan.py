"""План содержит только разрешённые зарегистрированные операции чтения."""

import re
from typing import Self

from pydantic import BaseModel, Field, model_validator

from src.tools.analysis import TITLES, tasks
from src.tools.calendar import PeriodIssue

LABELS = {
    **TITLES,
    "analyze_products": "Товары и прогноз продаж",
    "plan_products": "Выпуск и сырьё",
}


class TaskPlan(BaseModel):
    """Топологический порядок. Зависимый шаг читает результат предыдущего."""

    steps: tuple[str, ...] = Field(min_length=1, max_length=8)
    completed: int = Field(default=0, ge=0, le=8)

    @model_validator(mode="after")
    def check(self) -> Self:
        if (
            len(set(self.steps)) != len(self.steps)
            or set(self.steps) - LABELS.keys()
            or self.completed > len(self.steps)
        ):
            raise ValueError("Недопустимый или повторный шаг")
        if (
            "plan_products" in self.steps
            and "analyze_products" in self.steps
            and self.steps.index("plan_products") < self.steps.index("analyze_products")
        ):
            raise ValueError("Сначала нужен прогноз товара")
        return self


def build(task, available, forecast):
    """Применить зависимости до вызова инструментов и проверить доступность."""
    if not task:
        return None
    jobs = tasks(task)
    if (
        jobs == ["check_stock"]
        and task.article
        and task.channel
        and task.horizon
        and "forecast" in task.actions
    ):
        jobs.insert(0, "analyze_products")
    if task.drill:
        jobs.insert(0, "compare_revenue")
    s = task.prompt.casefold().replace("ё", "е")
    if task.channel_contribution and not jobs:
        jobs = ["compare_revenue"]
    if (
        not jobs
        and "forecast" in task.actions
        and task.channel
        and (task.article or task.group or "канал" in s or task.horizon)
        and ("plan" not in task.actions or task.article)
        and not re.search(
            "объясн|факт|готов|метод|последн|качеств|почему|сохраненн|остатк|материал",
            s,
        )
    ):
        jobs = ["analyze_products"]
        if "plan" in task.actions:
            jobs.append("plan_products")
    if (
        not jobs
        and "plan" in task.actions
        and not task.plan_id
        and forecast
        and not task.period
    ):
        jobs = ["plan_products"]
    if (
        not jobs
        and not task.pdf
        and not set(task.actions).intersection(
            {"compare", "recommend", "plan", "forecast", "refresh", "scenario"}
        )
        and not re.search("истори|сопостав|привяз|свяж|марж.*ниже", s)
        and (task.article or re.search(r"топ[ -]?\d+", s) and task.subject == "product")
    ):
        jobs = ["analyze_products"]
    if not jobs:
        return None
    if len(jobs) > 8:
        raise PeriodIssue(
            "Разделите задачу на два запроса. За раз выполняется до восьми шагов."
        )
    if set(jobs) - set(available):
        raise PeriodIssue(
            "Для этой задачи недоступен один из инструментов. Проверьте подключения."
        )
    skip = len(task.resume_after)
    if skip and (tuple(jobs[:skip]) != task.resume_after or skip >= len(jobs)):
        raise PeriodIssue("Состав поручения изменился. Уточните оставшуюся задачу.")
    return TaskPlan(steps=tuple(jobs), completed=skip)


def arguments(name, task):
    """Зафиксировать границы, сортировку и уровень до исполнения."""
    args = {}
    if name == "compare_revenue":
        args = {"baseline": task.baseline, "detail": "channels"}
        if task.period:
            args.update(kind=task.period.kind, start=task.period.start)
        if task.reference:
            args["reference_start"] = task.reference.start
    if name == "analyze_products":
        s = task.prompt.casefold()
        args = {
            "action": "read",
            "channel": task.channel,
            "query": task.article or None,
        }
        if "forecast" in task.actions:
            args.update(
                action="predict",
                level="product"
                if task.article
                else "group"
                if task.group
                else "channel",
                horizon=task.horizon or 4,
                query=task.article or task.group or None,
            )
        elif match := re.search(r"топ[ -]?(\d+)", s):
            size = int(match[1])
            if not 1 <= size <= 10:
                raise PeriodIssue("В рейтинге доступны от одной до десяти строк.")
            key = next(
                (
                    k
                    for k in (
                        "units",
                        "margin_percent",
                        "physical_stock",
                        "returned_units",
                    )
                    if k in task.metrics
                ),
                "revenue",
            )
            args.update(
                action="rank",
                limit=size,
                sort_by={"physical_stock": "stock", "returned_units": "returned"}.get(
                    key, key
                ),
            )
        elif "динамик" in s:
            args.update(action="trend")
        if task.period:
            args.update(kind=task.period.kind, start=task.period.start)
    return args
