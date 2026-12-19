from __future__ import annotations

import io
import zipfile

from docx import Document
from fastapi.testclient import TestClient
from openpyxl import Workbook

from app.main import app
from app.storage.local_blob import LocalBlobStorage


def _reset_settings(monkeypatch, tmp_path):
    from app.core.config import Settings, get_settings

    monkeypatch.chdir(tmp_path)
    settings = Settings(
        APP_ENV="test",
        DATABASE_ENABLED=True,
        DATABASE_URL=f"sqlite:///{tmp_path / 'hive.sqlite3'}",
    )
    monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)


def test_health_reports_v15_free_tier_limits(monkeypatch, tmp_path) -> None:
    _reset_settings(monkeypatch, tmp_path)
    client = TestClient(app)
    body = client.get("/health").json()
    assert body["build"] == "v1.31-production-readiness"
    assert body["free_tier"]["enabled"] is True
    assert "zip_extract_max_members" in body["free_tier"]["ingestion_limits"]


def test_docx_chunking_uses_document_extractor(monkeypatch, tmp_path) -> None:
    _reset_settings(monkeypatch, tmp_path)
    client = TestClient(app)
    assert client.post("/v1/db/init").json()["ok"] is True

    docx = tmp_path / "report.docx"
    document = Document()
    document.add_paragraph("HIVE DOCX report says Vectorize retrieval should use SQL chunks as source of truth.")
    document.save(docx)

    # This Word template includes a binary thumbnail, so seed it as a legacy object
    # to keep verifying the independent extraction path.
    key = "uploads/legacy-report.docx"
    LocalBlobStorage().put_file(
        docx, key, content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )

    chunk = client.post("/v1/files/chunk", json={"object_key": key, "test_run_id": "v15-docx"})
    assert chunk.status_code == 200
    body = chunk.json()
    assert body["ok"] is True
    assert body["chunking"]["chunk_count"] >= 1
    preview = body["chunks_preview"][0]["content"]
    assert "Vectorize retrieval" in preview
    assert body["source"]["extraction"]["extractor"] == "docx"


def test_zip_extract_text_chunks_nested_archive(monkeypatch, tmp_path) -> None:
    _reset_settings(monkeypatch, tmp_path)
    client = TestClient(app)
    assert client.post("/v1/db/init").json()["ok"] is True

    nested = io.BytesIO()
    with zipfile.ZipFile(nested, "w") as archive:
        archive.writestr("nested/report.txt", "Nested ZIP says deployment diagnostics need structured logs.")

    outer = io.BytesIO()
    with zipfile.ZipFile(outer, "w") as archive:
        archive.writestr("README.md", "Top-level archive says SQL fallback remains available.")
        archive.writestr("inner.zip", nested.getvalue())

    # Nested archives already in storage retain bounded extraction support.
    stored = tmp_path / "audit-pack.zip"
    stored.write_bytes(outer.getvalue())
    key = "uploads/legacy-audit-pack.zip"
    LocalBlobStorage().put_file(stored, key, content_type="application/zip")

    extract = client.post(
        "/v1/files/zip/extract-text",
        json={
            "object_key": key,
            "recursive": True,
            "chunk": True,
            "max_members": 10,
            "test_run_id": "v15-zip",
        },
    )
    assert extract.status_code == 200
    body = extract.json()
    assert body["ok"] is True
    assert body["extraction"]["summary"]["extracted_count"] == 2
    assert body["extraction"]["summary"]["nested_archives"] == 1
    assert "deployment diagnostics" in body["extracted_text_preview"]
    assert body["chunking"]["ok"] is True

    extracted_key = body["extracted_file"]["object_key"]
    search = client.get(
        "/v1/files/chunks/search",
        params={"key": extracted_key, "query": "deployment diagnostics structured logs", "limit": 3},
    )
    assert search.status_code == 200
    assert search.json()["count"] >= 1


def test_xlsx_extraction_is_bounded(tmp_path) -> None:
    from app.ingestion.text_extractors import extract_text_with_metadata

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Audit"
    for index in range(20):
        sheet.append(["row", index, "Vectorize semantic retrieval"])
    path = tmp_path / "audit.xlsx"
    workbook.save(path)

    result = extract_text_with_metadata(path, xlsx_max_rows_per_sheet=5, xlsx_max_sheets=1)
    assert result.supported is True
    assert result.extractor == "xlsx"
    assert result.truncated is True
    assert "Vectorize semantic retrieval" in result.text
