from types import SimpleNamespace

import pytest

from src.validation import documents
from src.validation.archive import Run


def test_document_archive_and_tamper(tmp_path, monkeypatch):
    run = Run.open("docs", True, tmp_path)
    run.put("w49", {"v": 1})
    r = SimpleNamespace(id="report", sections=range(7))
    c = SimpleNamespace(report_id="report", rows=[1])
    raw = b"%PDF-1.6\n%%EOF"
    monkeypatch.setattr(documents, "export_report_pdf", lambda _: raw)
    monkeypatch.setattr(documents, "product_pdf", lambda *a: raw)
    first = documents.documents(run, "w49", r, c)
    monkeypatch.setattr(documents, "export_report_pdf", lambda _: None)
    assert documents.documents(run, "w49", r, c) == first
    (run.folder / "w49-summary.pdf").write_bytes(b"edited")
    with pytest.raises(ValueError):
        documents.documents(run, "w49", r, c)
