"""Открытие из архива и ручное подтверждение соответствия товара."""

from uuid import UUID

from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

from src.chat.messages import Message, new_dialog
from src.integrations.marketplaces.rask_api import MARKET_IDS
from src.reports.owners.hybrid import hybrid_archive
from src.reports.product_links import confirm, suggestions
from src.tools.products import selected_products


def archive(app):
    return hybrid_archive(app.resolve_path(app.owner_reports_db_path), app.owner_id)


def label(run):
    p = run.period
    return f"{p.start:%d.%m.%Y} – {p.end:%d.%m.%Y} · версия {run.revision}"


async def discuss(runtime, run):
    report = await archive(runtime.settings).get(run.id)
    if not report:
        raise ValueError("Отчёт недоступен.")
    title = "Сводка · " + label(run)
    dialog = new_dialog(title)
    answer = Message(
        role="assistant",
        content="Сохранённая сводка · " + label(run),
        owner_report_id=run.id,
        attachment=True,
        document_name=f"Сводка_{run.period.start}_{run.period.end}_v{run.revision}.pdf",
    )
    from src.chat.charts import add_summary

    add_summary(answer, report)
    dialog.messages = [answer.saved()]
    dialog.history = [
        ModelRequest(parts=[UserPromptPart(title)]),
        ModelResponse(
            parts=[TextPart(answer.content)], metadata={"owner_report_id": run.id}
        ),
    ]
    await runtime.memory.save_conversation(dialog)
    return dialog


async def candidates(app, message):
    report, catalog, rows = await selected_products(
        archive(app), message.owner_report_id, message.product_action
    )
    row = rows[0]
    matches = suggestions(catalog, row)
    items = {
        r.key: r
        for r in catalog.rows
        if r.channel not in MARKET_IDS
        and (row.channel in MARKET_IDS or row.key == r.key)
    }
    return (
        report,
        row,
        sorted(items.values(), key=lambda i: (i.key not in matches, i.label)),
    )


async def link(app, message, index, variant):
    report, row, options = await candidates(app, message)
    if not 0 <= index < len(options):
        raise ValueError("Выберите товар.")
    return await confirm(
        archive(app),
        report,
        row,
        options[index],
        UUID(variant) if variant else UUID(int=0),
        "ручная проверка",
    )
