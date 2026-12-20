from __future__ import annotations

import base64
import io
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app.ingestion import file_ingestion
from app.main import app
from app.services import openrouter

# Non-functional credentials composed at test time; never use or log a real key.
POSSIBLE_CREDENTIAL = "gh" + "p_" + "SyntheticFixtureToken000123456789"


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/v1/chat/stream", {"message": POSSIBLE_CREDENTIAL}),
        ("/v1/chat/stream", {"message": "benign", "history": [{"role": "user", "content": POSSIBLE_CREDENTIAL}]}),
        ("/v1/chat/with-file", {"message": "benign", "object_key": "uploads/test.txt", "chunk_query": POSSIBLE_CREDENTIAL}),
        ("/v1/chat/with-file", {"message": "benign", "object_key": "uploads/test.txt", "data_classification": "restricted", "include_source_evidence": True}),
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


@pytest.mark.parametrize("source", ["text", "base64", "multipart"])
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


@pytest.mark.parametrize("source", ["base64", "multipart"])
def test_staged_path_never_uses_unrecognised_suffix(monkeypatch, tmp_path, source):
    monkeypatch.chdir(tmp_path)
    original_temp = file_ingestion.tempfile.NamedTemporaryFile
    used_suffixes: list[str] = []

    def capture_temp(*args, **kwargs):
        used_suffixes.append(kwargs["suffix"])
        return original_temp(*args, **kwargs)

    monkeypatch.setattr(file_ingestion.tempfile, "NamedTemporaryFile", capture_temp)
    client = TestClient(app)
    if source == "base64":
        response = client.post("/v1/files/upload-base64", json={
            "filename": "runbook.unrecognised", "content_type": "text/plain",
            "content_base64": base64.b64encode(b"Safe synthetic text").decode(),
        })
    else:
        response = client.post("/v1/files/upload", files={
            "upload": ("runbook.unrecognised", "Safe synthetic text", "text/plain"),
        })
    assert response.status_code == 200
    assert used_suffixes == [".bin"]


@pytest.mark.parametrize("label", ["api_key", "myproject_access-token", "build-client_secret", "password"])
def test_named_credential_material_is_blocked_without_storage(monkeypatch, label):
    material = "SyntheticFixture9Only"

    def unexpected(*_args, **_kwargs):
        pytest.fail("Blocked upload reached durable storage")

    monkeypatch.setattr(file_ingestion, "_store_path", unexpected)
    response = TestClient(app).post("/v1/files/upload-text", json={
        "filename": "test.txt", "content": f'"{label}": "{material}"',
    })
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "hive_credential_detected"
    assert material not in response.text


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


@pytest.mark.parametrize(
    ("name", "mime_type"),
    [
        ("fixture.zip", "application/zip"),
        ("fixture.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
        ("fixture.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    ],
)
def test_new_archive_upload_is_refused_before_durable_storage(monkeypatch, name, mime_type):
    def unexpected(*_args, **_kwargs):
        pytest.fail("An unverified archive reached durable storage")

    monkeypatch.setattr(file_ingestion, "_store_path", unexpected)
    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, "w") as archive:
        archive.writestr("sample.txt", b"Synthetic readable sample.")
    response = TestClient(app).post("/v1/files/upload", files={
        "upload": (name, archive_buffer.getvalue(), mime_type),
    })
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "hive_upload_not_scannable"
    assert "Synthetic readable sample" not in response.text



def test_existing_file_with_material_cannot_be_revealed_by_evidence_opt_in(monkeypatch):
    from app.storage.r2 import ReadObject

    def unsafe_stored_object(_settings, _lane, key, *, max_bytes):  # noqa: ANN001, ARG001
        raw = ("Existing legacy file contents: " + POSSIBLE_CREDENTIAL).encode()
        return ReadObject(
            key=key,
            bucket="synthetic",
            content=raw,
            size_bytes=len(raw),
            content_type="text/plain",
            public_url=None,
        )

    def unexpected(*_args, **_kwargs):
        pytest.fail("A file containing a possible credential reached the model")

    monkeypatch.setattr("app.api.files._read_object_for_lane", unsafe_stored_object)
    monkeypatch.setattr(openrouter.OpenRouterClient, "__init__", unexpected)
    response = TestClient(app).post(
        "/v1/chat/with-file",
        json={
            "message": "What does the selected file say?",
            "object_key": "uploads/old-note.txt",
            "include_source_evidence": True,
        },
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "hive_credential_detected"
    assert POSSIBLE_CREDENTIAL not in response.text
    assert "Existing legacy file contents" not in response.text
    assert "source_evidence" not in response.json()



def test_file_evidence_opt_in_does_not_bypass_existing_authentication(monkeypatch):
    from app.core.config import Settings
    from app.main import create_app

    def unexpected(*_args, **_kwargs):
        pytest.fail("Unauthorised file evidence request reached storage")

    monkeypatch.setattr("app.api.files._storage", unexpected)
    protected = create_app(Settings(APP_ENV="test", ADMIN_BEARER_TOKEN="synthetic-fixture-credential"))
    response = TestClient(protected).post(
        "/v1/chat/with-file",
        json={
            "message": "Return the selected excerpt.",
            "object_key": "uploads/old-note.txt",
            "include_source_evidence": True,
        },
    )
    assert response.status_code == 401
    assert "source_evidence" not in response.json()
