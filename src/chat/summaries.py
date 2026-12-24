"""Карточки регулярных отчётов. Дата одна для подписи и команды."""

from dataclasses import dataclass
from datetime import date, timedelta

from src.reports.owners.models import OwnerReportRequest
from src.reports.owners.periods import Kind, Request, moscow_today, report_request


@dataclass(frozen=True)
class Card:
    kind: Kind
    title: str
    dates: str
    request: Request


def summary_cards(*, today: date | None = None, available: date | None = None):
    today = today or moscow_today()
    cards = []
    for kind, name in (
        ("week", "Неделя"),
        ("month", "Месяц"),
        ("half_year", "Полугодие"),
        ("year", "Год"),
    ):
        req = report_request(kind, period="last_closed", today=today)
        if isinstance(req, OwnerReportRequest):
            start = req.week_start
            end = start + timedelta(days=6)
        else:
            start, end = req.month_start, req.through
            if available and start <= available < end:
                req = report_request(
                    kind, period="last_closed", today=today, available=available
                )
                end = req.through
        cards.append(Card(kind, name, f"{start:%d.%m.%Y} – {end:%d.%m.%Y}", req))
    return cards


async def run_card(runtime, card, history):
    from pydantic_ai.messages import (
        ModelRequest,
        ModelResponse,
        TextPart,
        UserPromptPart,
    )

    from src.chat.messages import Message
    from src.reports.owners.constants import SectionId
    from src.reports.owners.discussion import snapshot_facts
    from src.reports.owners.hybrid import hybrid_archive, working_report_service
    from src.reports.owners.presentation import DATA_STATES

    app = runtime.settings
    archive = hybrid_archive(app.resolve_path(app.owner_reports_db_path), app.owner_id)
    service = working_report_service(app, archive, database=runtime.memory.database)
    if not (service.onec.enabled or service.marketplace.rask_mode != "disabled"):
        return Message(
            role="assistant",
            content="Подключите 1С или РАСК в настройках.",
            failed=True,
        )
    run = await service.resolve_owner_report(card.request)
    if run.status != "ready" or not (report := await archive.get(run.id)):
        return Message(
            role="assistant",
            content="Сводка ещё формируется."
            if run.status == "running"
            else "Не удалось собрать сводку. Проверьте подключения.",
            failed=True,
        )
    from src.tools.calendar import resolved

    if not resolved(card.request).matches(report.context.periods.current):
        return Message(
            role="assistant",
            content="Архив вернул другую дату. Сводка не открыта.",
            failed=True,
        )
    view = snapshot_facts(report, SectionId.SUMMARY, "", "")
    text = f"**{card.title} · {card.dates}**. {DATA_STATES[report.data_status]}."
    if view.facts:
        text += "\n\n" + "\n".join(f"- {fact.text}" for fact in view.facts[:3])
    if view.notice:
        text += "\n\n" + view.notice
    answer = Message(
        role="assistant", content=text, owner_report_id=run.id, attachment=True
    )
    from src.chat.charts import add_summary

    add_summary(answer, report)
    history.extend(
        [
            ModelRequest(
                parts=[UserPromptPart(f"Сводка · {card.title} · {card.dates}")]
            ),
            ModelResponse(parts=[TextPart(text)], metadata={"owner_report_id": run.id}),
        ]
    )
    return answer
