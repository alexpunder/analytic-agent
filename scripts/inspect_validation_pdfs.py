# /// script
# requires-python = ">=3.12"
# dependencies = ["pypdf==7.4.2"]
# ///
"""Извлечь контрольные ячейки из частного PDF или обследовать локальный выпуск."""

import json
import re
import sys
from pathlib import Path

from pypdf import PdfReader


def reference():
    doc = PdfReader(next(Path("docs").glob("*ЛПР*.pdf")))
    if (
        "30.11" not in doc.pages[0].extract_text()
        or "06.12.2026" not in doc.pages[0].extract_text()
    ):
        raise ValueError("Не та контрольная неделя")
    labels = {
        "Розница": "retail",
        "ИМ": "online",
        "Опт": "wholesale",
        "ЗЯ": "golden_apple",
        "WB": "wb",
        "Ozon": "ozon",
        "Яндекс Маркет": "yandex",
        "Итого": "total",
    }
    rows = {}
    page = (
        doc.pages[1].extract_text().translate({i + 0xE071: str(i) for i in range(10)})
    )
    for line in page.splitlines():
        for label, key in labels.items():
            if (
                line.startswith(label + " ")
                and line.count("₽") >= 3
                and key not in rows
            ):
                amounts = [
                    int(x.replace(" ", ""))
                    for x in re.findall(r"(\d{1,3}(?: \d{3})*) ₽", line)
                ]
                if len(amounts) >= 3:
                    rows[key] = amounts
    if len(rows) != 8:
        raise ValueError("Не удалось подтвердить строки эталона")
    return rows


def inspect(path):
    doc = PdfReader(path)
    text = "".join(doc.pages[0].extract_text().replace("\u202f", "").split())
    return {
        "pages": len(doc.pages),
        "front": text,
        "tail": bool(doc.pages[-1].extract_text().strip()),
    }


if __name__ == "__main__" and sys.argv[1:] != ["--prepare"]:
    print(json.dumps(reference() if len(sys.argv) == 1 else inspect(Path(sys.argv[1]))))
