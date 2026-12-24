"""Выбор PDF-экспорта для интерфейса, CLI и почтового выпуска."""

import os
import sys
from pathlib import Path

from src.reports.owners.models import OwnerReport


def weasyprint_executable() -> Path | None:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent / "renderer" / "weasyprint.exe"
    if path := os.environ.get("AGENT_WEASYPRINT_EXE"):
        return Path(path).expanduser().resolve()
    executable = Path(sys.prefix) / "renderer" / "weasyprint.exe"
    return executable if executable.is_file() else None


def export_report_pdf(report: OwnerReport) -> bytes:
    """Сформировать отчёт через проверенный локальный конвертер."""
    from src.reports.owners.weasy_pdf import render_report_weasyprint

    return render_report_weasyprint(report, weasyprint_executable())
