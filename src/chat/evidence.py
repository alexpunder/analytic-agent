"""Воспроизводимые основания ответа, без сырых строк источников."""

from src.chat.actions import archive
from src.reports.owners.coverage import SOURCES, coverage_notice
from src.reports.owners.grounding import _literal
from src.reports.owners.summary import OwnerReportView


async def trace(settings, message, parts):
    ident = message.owner_report_id
    if not ident or not parts:
        return
    report = await archive(settings).get(ident)
    if not report:
        return
    names = {
        s.id: SOURCES.get(s.binding_key, "Источник отчёта") for s in report.sources
    }
    for part in parts:
        try:
            v = (
                OwnerReportView.model_validate_json(part.content)
                if isinstance(part.content, str)
                else OwnerReportView.model_validate(part.content)
            )
        except ValueError:
            continue
        if not v.run or v.run.id != ident:
            continue
        for f in v.facts:
            if _literal(f.text) not in message.content:
                continue
            sources = sorted({names[x] for x in f.source_refs if x in names})
            message.evidence.append(
                {
                    "tool": part.tool_name,
                    "report": ident,
                    "revision": v.run.revision,
                    "fact": f.id,
                    "refs": list(f.source_refs),
                    "label": f.section
                    + " · "
                    + (", ".join(sources) or "сохранённая версия")
                    + " · "
                    + f"{v.run.period.start:%d.%m.%Y}–{v.run.period.end:%d.%m.%Y}",
                }
            )
    note = coverage_notice(report)
    if note and note not in message.content and _literal(note) not in message.content:
        message.evidence.append(
            {"report": ident, "revision": report.revision, "label": note}
        )
