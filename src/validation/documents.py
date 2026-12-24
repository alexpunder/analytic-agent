"""Проверка двух видов PDF с контролем привязки к замороженным входам."""

from src.reports.owners.pdf_exports import export_report_pdf
from src.reports.product_pdf import product_pdf
from src.validation.archive import checksum


def inspect_pdf(run, key, report, catalog):
    import json
    import subprocess
    from decimal import ROUND_HALF_UP, Decimal

    from src.reports.product_pdf import number
    from src.validation.archive import compare
    from src.validation.direct import values

    command = [
        "uv",
        "run",
        "--offline",
        "--script",
        "scripts/inspect_validation_pdfs.py",
    ]
    if key is None:
        return json.loads(subprocess.check_output(command))
    checks = []
    for kind in ("summary", "products"):
        path = run.folder / f"{key}-{kind}.pdf"
        if not path.exists():
            checks.append(compare(kind, "pdf", None))
            continue
        details = json.loads(subprocess.check_output([*command, str(path)]))
        front = details["front"]
        checks.append(
            compare(
                kind + "/pages",
                True,
                details["pages"] >= (7 if kind == "summary" else 1) and details["tail"],
            )
        )
        if kind == "summary":
            money = values(report.sections[0].payload).get("revenue")
            if money is not None:
                text = str(money.quantize(Decimal(1), rounding=ROUND_HALF_UP))
                checks.append(compare(kind + "/total", True, text + "₽" in front))
        else:
            text = "".join(number(sum(r.revenue for r in catalog.rows)).split())
            checks.append(compare(kind + "/total", True, text in front))
            checks.append(
                compare(kind + "/count", True, str(len(catalog.rows)) in front)
            )
    return checks


def documents(run, key, report, catalog):
    if report.id != catalog.report_id or len(report.sections) != 7:
        raise ValueError("Нарушена привязка разделов или каталога")
    checks = {}
    for kind in ("summary", "products"):
        path = run.folder / f"{key}-{kind}.pdf"
        proof = path.with_suffix(".sha256")
        if not path.exists() or not proof.exists():
            if kind == "products" and not catalog.rows:
                checks[kind] = None
                continue
            data = (
                export_report_pdf(report)
                if kind == "summary"
                else product_pdf(report, catalog, catalog.rows)
            )
            if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-100:]:
                raise ValueError("Некорректный PDF")
            path.write_bytes(data)
            proof.write_text(
                run.meta["files"][key]["digest"] + "/" + checksum(data),
                encoding="ascii",
            )
        digest = checksum(path.read_bytes())
        if proof.read_text("ascii") != run.meta["files"][key]["digest"] + "/" + digest:
            raise ValueError("Изменился архивный PDF или его привязка")
        checks[kind] = digest
    return checks
