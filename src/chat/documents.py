"""Воспроизводимые локальные вложения конкретной версии отчёта."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

from src.core.config import PROJECT_ROOT
from src.reports.owners.hybrid import hybrid_archive
from src.reports.owners.pdf_exports import export_report_pdf
from src.reports.product_pdf import product_pdf
from src.tools.products import selected_products

PDF_VERSION = "chat-pdf-v1"


async def document_path(app, message, *, directory: Path | None = None):
    if not message.owner_report_id or not message.attachment:
        raise ValueError("Для этого сообщения нет документа.")
    store = hybrid_archive(app.resolve_path(app.owner_reports_db_path), app.owner_id)
    action = message.product_action
    if action and action.kind != "pdf":
        raise ValueError("Ожидается документ.")
    report = await store.get(message.owner_report_id)
    if not report:
        raise ValueError("Исходный снимок недоступен.")
    period = report.context.periods.current
    title = "Товары" if action else "Сводка"
    renderer = "weasyprint"
    recipe = [
        PDF_VERSION,
        renderer,
        store.scope,
        report.id,
        report.context.methodology_version,
        report.revision,
        action.model_dump() if action else None,
    ]
    choice = getattr(message, "selection", {}) or {}
    study_id = choice.get("study_id") if not action else None
    if study_id:
        title = "Исследование"
        recipe.extend([title, choice.get("catalog"), study_id])
    key = hashlib.sha256(json.dumps(recipe, sort_keys=True).encode()).hexdigest()
    folder = (directory or PROJECT_ROOT / "data" / "reports") / key
    target = folder / f"{title}_{period.start}_{period.end}_v{report.revision}.pdf"
    if target.is_file():
        with target.open("rb") as file:
            if file.read(5) == b"%PDF-":
                return target
    if study_id:
        from src.reports.study import read_study, render_study

        record = await read_study(store, report.id, choice.get("catalog"), study_id)
        content = await asyncio.to_thread(render_study, record)
    elif action:
        triple = await selected_products(store, report.id, action)
        content = await asyncio.to_thread(product_pdf, *triple)
    else:
        content = await asyncio.to_thread(export_report_pdf, report)
    if not content.startswith(b"%PDF-"):
        raise ValueError("Не удалось создать PDF.")
    folder.mkdir(exist_ok=True, parents=True)
    temp = folder / (uuid4().hex + ".tmp")
    try:
        temp.write_bytes(content)
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)
    return target


async def prepare_document(app, message, notify):
    notify("Формирую PDF…")
    try:
        path = await document_path(app, message)
        message.document_name = path.name
    except (ValueError, OSError, RuntimeError):
        message.warnings.append(
            "PDF пока недоступен. Повторите создание документа из сохранённой версии."
        )


async def open_document(app, message):
    path = await document_path(app, message)
    os.startfile(path)


async def save_document(app, message, destination):
    path = await document_path(app, message)
    if destination.suffix.lower() != ".pdf":
        raise ValueError("Выберите файл PDF.")
    if path.resolve() != destination.resolve():
        with destination.open("xb") as target:
            target.write(path.read_bytes())
