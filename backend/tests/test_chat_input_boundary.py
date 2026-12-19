from __future__ import annotations

import base64
import io
import tracemalloc
import zipfile
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app.ingestion import file_ingestion
from app.main import app
from app.services import openrouter
from app.services.chat_input_boundary import screen_chat_upload

# Non-functional credentials composed at test time; never use or log a real key.
POSSIBLE_CREDENTIAL = "gh" + "p_" + "SyntheticFixtureToken000123456789"


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/v1/chat/stream", {"message": POSSIBLE_CREDENTIAL}),
        ("/v1/chat/stream", {"message": "benign", "history": [{"role": "user", "content": POSSIBLE_CREDENTIAL}]}),
        ("/v1/chat/with-file", {"message": "benign", "object_key": "uploads/test.txt", "chunk_query": POSSIBLE_CREDENTIAL}),
        ("/v1/chat/with-file", {"message": "benign", "object_key": "uploads/test.txt", "data_classification": "restricted"}),
        ("/v1/chat/stream", {"message": "benign", "data_classification": "confidential"}),
    ],
)
def test_input_blocked_before_model_or_file_read(monkeypatch, path, payload):
    def unexpected(*_args, **_kwargs):
        pytest.fail("Blocked input reached the model or file store")

    monkeypatch.setattr(openrouter.OpenRouterClient, "__init__", unexpected)
    monkeypatch.setattr("app.api.files._storage", unexpected)
    response = TestClient(app).post(path, json=payload)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] in {"hive_credential_detected", "hive_restricted_input_blocked"}
    assert POSSIBLE_CREDENTIAL not in response.text


@pytest.mark.parametrize("source", ["text", "base64", "multipart", "zip"])
def test_upload_blocked_before_durable_write(monkeypatch, source):
    temporary_paths: list[Path] = []
    original_temp = file_ingestion.tempfile.NamedTemporaryFile

    def capture_temp(*args, **kwargs):
        handle = original_temp(*args, **kwargs)
        temporary_paths.append(Path(handle.name))
        return handle

    def unexpected(*_args, **_kwargs):
        pytest.fail("Blocked upload reached durable storage")

    monkeypatch.setattr(file_ingestion.tempfile, "NamedTemporaryFile", capture_temp)
    monkeypatch.setattr(file_ingestion, "_store_path", unexpected)
    client = TestClient(app)
    if source == "text":
        response = client.post("/v1/files/upload-text", json={"filename": "note.txt", "content": POSSIBLE_CREDENTIAL})
    elif source == "base64":
        response = client.post("/v1/files/upload-base64", json={
            "filename": "note.txt", "content_type": "text/plain",
            "content_base64": base64.b64encode(POSSIBLE_CREDENTIAL.encode()).decode(),
        })
    elif source == "zip":
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("inside.txt", POSSIBLE_CREDENTIAL)
        response = client.post("/v1/files/upload", files={"upload": ("note.zip", data.getvalue(), "application/zip")})
    else:
        response = client.post("/v1/files/upload", files={"upload": ("note.txt", POSSIBLE_CREDENTIAL, "text/plain")})
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "hive_credential_detected"
    assert POSSIBLE_CREDENTIAL not in response.text
    assert temporary_paths and all(not path.exists() for path in temporary_paths)


def test_harmless_reference_can_be_uploaded(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    response = TestClient(app).post("/v1/files/upload-text", json={
        "filename": "runbook.txt",
        "content": "Set api_key=KDP_API_KEY by reference to the vault, never by value."
    })
    assert response.status_code == 200


def _pdf_bytes(text: str | None) -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=300)
    if text:
        font = DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        })
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})
        })
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 15 150 Td ({text}) Tj ET".encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


@pytest.mark.parametrize(
    ("text", "code"),
    [(POSSIBLE_CREDENTIAL, "hive_credential_detected"), (None, "hive_upload_not_scannable")],
)
def test_pdf_screening_blocks_credentials_or_missing_text_without_storing(monkeypatch, text, code):
    def unexpected(*_args, **_kwargs):
        pytest.fail("Blocked PDF reached durable storage")

    monkeypatch.setattr(file_ingestion, "_store_path", unexpected)
    response = TestClient(app).post("/v1/files/upload", files={
        "upload": ("handbook.pdf", _pdf_bytes(text), "application/pdf"),
    })
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == code
    assert POSSIBLE_CREDENTIAL not in response.text


def test_clean_text_pdf_still_works(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    response = TestClient(app).post("/v1/files/upload", files={
        "upload": ("handbook.pdf", _pdf_bytes("Review the synthetic handbook."), "application/pdf"),
    })
    assert response.status_code == 200


def test_opaque_nested_archive_is_not_admitted(monkeypatch):
    def unexpected(*_args, **_kwargs):
        pytest.fail("An unscannable archive reached durable storage")

    monkeypatch.setattr(file_ingestion, "_store_path", unexpected)
    nested = io.BytesIO()
    with zipfile.ZipFile(nested, "w") as archive:
        archive.writestr("inner.zip", b"synthetic opaque member")
    response = TestClient(app).post("/v1/files/upload", files={
        "upload": ("fixture.zip", nested.getvalue(), "application/zip"),
    })
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "hive_upload_not_scannable"


def _append_expanding_zip_member(
    archive: zipfile.ZipFile, name: str, size: int
) -> None:
    """Append a compressible member without materialising the decompressed payload."""
    with archive.open(name, "w") as member:
        block = b"a" * 64 * 1024
        remaining = size
        while remaining > 0:
            piece = block[: min(len(block), remaining)]
            member.write(piece)
            remaining -= len(piece)


def _write_zip_members(path: Path, members: dict[str, int]) -> None:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, size in members.items():
            _append_expanding_zip_member(archive, name, size)


def test_zip_member_cap_stops_decompression_before_full_read(tmp_path):
    archive_path = tmp_path / "member-cap.zip"
    # 16 MiB of compressible data: tiny on disk, but a full read would allocate 16 MiB.
    _write_zip_members(archive_path, {"large.txt": 16 * 1024 * 1024})

    tracemalloc.start()
    tracemalloc.reset_peak()
    try:
        with pytest.raises(HTTPException) as excinfo:
            screen_chat_upload(
                archive_path,
                filename="member-cap.zip",
                pdf_max_pages=10,
                max_chars=10_000,
                max_archive_files=10,
                # Per-member cap is 4 MiB; the cumulative cap is 16 MiB.
                max_archive_bytes=100 * 1024 * 1024,
            )
    finally:
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

    assert excinfo.value.status_code == 422
    assert excinfo.value.detail["code"] == "hive_upload_not_scannable"
    # The 4 MiB per-member cap must be enforced while decompressing, not after
    # reading all 16 MiB.
    assert peak < 6 * 1024 * 1024


def test_zip_total_cap_stops_decompression_before_full_read(tmp_path):
    archive_path = tmp_path / "total-cap.zip"
    # Eight 4 MiB members are each at the per-member cap, but total 32 MiB
    # exceeds the 16 MiB cumulative cap.
    _write_zip_members(
        archive_path,
        {f"member-{index}.txt": 4 * 1024 * 1024 for index in range(8)},
    )

    tracemalloc.start()
    tracemalloc.reset_peak()
    try:
        with pytest.raises(HTTPException) as excinfo:
            screen_chat_upload(
                archive_path,
                filename="total-cap.zip",
                pdf_max_pages=10,
                max_chars=10_000,
                max_archive_files=10,
                max_archive_bytes=100 * 1024 * 1024,
            )
    finally:
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

    assert excinfo.value.status_code == 422
    assert excinfo.value.detail["code"] == "hive_upload_not_scannable"
    # The cumulative cap must stop at 16 MiB rather than buffering all 32 MiB.
    # Transient buffering of the current member keeps the peak below 24 MiB.
    assert peak < 24 * 1024 * 1024


def test_zip_member_at_exact_member_cap_is_accepted(tmp_path):
    archive_path = tmp_path / "exact-member-cap.zip"
    _write_zip_members(archive_path, {"exact.txt": 1024 * 1024})

    screen_chat_upload(
        archive_path,
        filename="exact-member-cap.zip",
        pdf_max_pages=10,
        max_chars=10_000,
        max_archive_files=10,
        max_archive_bytes=1024 * 1024,
    )


def test_zip_total_at_exact_cumulative_cap_is_accepted(tmp_path):
    archive_path = tmp_path / "exact-total-cap.zip"
    _write_zip_members(
        archive_path,
        {"one.txt": 512 * 1024, "two.txt": 512 * 1024},
    )

    screen_chat_upload(
        archive_path,
        filename="exact-total-cap.zip",
        pdf_max_pages=10,
        max_chars=10_000,
        max_archive_files=10,
        max_archive_bytes=1024 * 1024,
    )
