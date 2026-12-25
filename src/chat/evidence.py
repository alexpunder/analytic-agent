"""Воспроизводимые основания ответа, без сырых строк источников."""

from src.chat.actions import archive
from src.reports.owners.coverage import SOURCES, coverage_notice
from src.reports.owners.grounding import _literal
from src.reports.owners.summary import OwnerReportView
from src.tools.calendar import PeriodIssue


def verify_steps(message, parts, task):
    """Проверить все исполненные шаги, включая результаты до точки остановки."""
    plan = getattr(message, "execution", None)
    if not plan:
        return
    expected = plan["steps"][len(task.resume_after) : plan["completed"]]
    if [p.tool_name for p in parts[: len(expected)]] != expected:
        raise PeriodIssue("Состав результата не совпал с поручением. Повторите запрос.")
    facts = {
        (r["tool"], r["fact"])
        for r in message.evidence
        if r.get("refs") and r.get("report") == message.owner_report_id
    }
    for part in parts[: len(expected)]:
        view = OwnerReportView.model_validate(part.content)
        if (
            not view.run
            or view.run.id != message.owner_report_id
            or task.period
            and not task.period.matches(view.run.period)
            or not any((part.tool_name, f.id) in facts for f in view.facts)
            or any(
                (part.tool_name, f.id) not in facts
                for f in view.facts
                if _literal(f.text) in message.content
            )
        ):
            raise PeriodIssue(
                "Не удалось подтвердить период или основания всех шагов. Выводы не показаны."
            )
    if plan["completed"] < len(plan["steps"]) and expected:
        message.warnings.append(
            "Поручение выполнено частично. После уточнения можно продолжить."
        )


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
