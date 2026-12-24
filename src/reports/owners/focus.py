"""Контекст готовых версий извлекается из полной истории одной беседы."""

from pydantic_ai.messages import ModelMessage, ModelResponse

from src.reports.owners.grounding import owner_parts
from src.reports.owners.summary import OwnerReportView


def report_focus(history: list[ModelMessage]) -> tuple[str, ...]:
    """От последней обсуждавшейся версии к более ранним, без неудачных попыток."""
    found: dict[str, None] = {}
    for message in reversed(history):
        if isinstance(message, ModelResponse):
            report_id = (message.metadata or {}).get("owner_report_id")
            if isinstance(report_id, str) and report_id:
                found[report_id] = None
        for part in reversed(owner_parts([message])):
            try:
                view = (
                    OwnerReportView.model_validate_json(part.content)
                    if isinstance(part.content, str)
                    else OwnerReportView.model_validate(part.content)
                )
            except ValueError:
                continue
            if view.run and view.run.status == "ready" and view.run.mode == "hybrid":
                found[view.run.id] = None
        if len(found) >= 2:
            break
    return tuple(found)[:2]


def last_view(history: list[ModelMessage]) -> OwnerReportView | None:
    """Извлечь только подтверждённый инструментами результат текущего хода."""
    if parts := owner_parts(history):
        content = parts[-1].content
        try:
            return (
                OwnerReportView.model_validate_json(content)
                if isinstance(content, str)
                else OwnerReportView.model_validate(content)
            )
        except ValueError:
            return None
    return None


def forecast_focus(history, report_id):
    """Найти предыдущий успешный прогноз именно этой сводки."""
    for message in reversed(history):
        view = last_view([message])
        if view and view.run and view.run.id == report_id and view.forecast_ref:
            return view.forecast_ref
    return None
