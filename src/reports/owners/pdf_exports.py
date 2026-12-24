"""Выбор PDF-экспорта для интерфейса, CLI и почтового выпуска."""

import os
import sys
from pathlib import Path
from typing import Literal

from src.reports.owners.models import OwnerReport
from src.reports.owners.pdf import render_report_pdf

PdfRenderer = Literal["reportlab", "weasyprint"]


def weasyprint_executable() -> Path | None:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent / "renderer" / "weasyprint.exe"
    if path := os.environ.get("AGENT_WEASYPRINT_EXE"):
        return Path(path).expanduser().resolve()
    return None


def available_pdf_renderers() -> tuple[PdfRenderer, ...]:
    if getattr(sys, "frozen", False):
        return ("weasyprint",)
    return ("reportlab", "weasyprint") if weasyprint_executable() else ("reportlab",)


def export_report_pdf(
    report: OwnerReport, *, renderer: PdfRenderer | None = None
) -> bytes:
    """Выпустить PDF из сохранённого снимка через доступный движок."""
    available = available_pdf_renderers()
    selected = renderer or available[0]
    if selected not in available:
        raise ValueError(f"Движок PDF «{selected}» недоступен для этой сборки.")
    if selected == "reportlab":
        return render_report_pdf(report)

    from src.reports.owners.weasy_pdf import render_report_weasyprint

    return render_report_weasyprint(report, weasyprint_executable())
