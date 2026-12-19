"""First-party HIVE chat and upload boundary. No raw findings leave this module."""

from __future__ import annotations

import re
import zlib
from pathlib import Path
from zipfile import ZipFile, ZipInfo

from fastapi import HTTPException

from app.ingestion.text_extractors import extract_text_with_metadata

_CREDENTIAL_PATTERNS = (
    re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{26,}|sk-[A-Za-z0-9_-]{24,})\b"),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{18,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\b[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@", re.IGNORECASE),
)
_AUTH = re.compile(r"\b(?:Bearer|Basic)\s+([A-Za-z0-9_./+=~-]{12,})", re.IGNORECASE)
_LITERAL = re.compile(
    r"""(?im)\b(?:[a-z][a-z0-9]*_)*(?:api[_-]?key|access[_-]?token|auth[_-]?token|service[_-]?token|"""
    r"""client[_-]?secret|password|passwd|private[_-]?key|secret[_-]?key)["']?\s*[:=]\s*"""
    r"""["']?([A-Za-z0-9_!#$%&*+./=@~-]{8,})(?=["'\s,;}\]]|$)"""
)
_SAFE_PLACEHOLDER = re.compile(
    r"(?i)^(?:redacted|placeholder|replace[_-]?me|change[_-]?me|example|your[_-](?:api[_-]key|access[_-]token|token|password|secret))$"
)
_REFERENCE_NAME = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*_(?:KEY|TOKEN|SECRET|PASSWORD)")


def _header_has_material(value: str) -> bool:
    # A matched Bearer/Basic value is credential material regardless of its
    # alphabet. Only explicitly recognized safe placeholders are exempt.
    return not _SAFE_PLACEHOLDER.match(value)


def require_credential_free(*texts: str) -> None:
    """Reject recognisable credentials with a fixed, non-reflective error."""
    for text in texts:
        if any(pattern.search(text) for pattern in _CREDENTIAL_PATTERNS) or any(
            _header_has_material(value) for value in _AUTH.findall(text)
        ) or any(
            not (_SAFE_PLACEHOLDER.fullmatch(value) or _REFERENCE_NAME.fullmatch(value))
            for value in _LITERAL.findall(text)
        ):
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "hive_credential_detected",
                    "message": "Possible credential blocked. Remove the secret and use its vault reference instead.",
                },
            )


def require_ordinary_classification(classification: str) -> None:
    if classification in {"confidential", "restricted"}:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "hive_restricted_input_blocked",
                "message": "Ordinary HIVE Chat accepts redacted material only. Do not send unredacted sensitive content here.",
            },
        )


def upload_cannot_be_screened() -> HTTPException:
    return HTTPException(
        status_code=422,
        detail={
            "code": "hive_upload_not_scannable",
            "message": "HIVE could not screen the complete upload. Use redacted UTF-8 text, a text-only PDF, or a scannable office document.",
        },
    )


_ARCHIVE_READ_CHUNK = 64 * 1024


def _read_member_bounded(
    archive: ZipFile,
    member: ZipInfo,
    *,
    member_limit: int,
    remaining_limit: int,
) -> tuple[bytes, int]:
    """Read one member through EOF under incremental per-member and total caps.

    Decompressed bytes are counted as they arrive, so a member cannot force the
    process to buffer beyond the applicable cap before it is rejected.
    """
    chunks: list[bytes] = []
    total = 0
    crc = 0
    allowed_total = min(member_limit, remaining_limit)
    with archive.open(member) as content:
        while True:
            lookahead = allowed_total + 1 - total
            if lookahead <= 0:
                raise upload_cannot_be_screened()
            chunk = content.read(min(_ARCHIVE_READ_CHUNK, lookahead))
            if not chunk:
                break
            if total + len(chunk) > allowed_total:
                raise upload_cannot_be_screened()
            total += len(chunk)
            crc = zlib.crc32(chunk, crc)
            chunks.append(chunk)
    if total != member.file_size or crc != member.CRC:
        raise upload_cannot_be_screened()
    return b"".join(chunks), total


def _screen_utf8(data: bytes, *, allow_blank: bool = False) -> None:
    try:
        decoded = data.decode("utf-8-sig")
    except UnicodeError:
        raise upload_cannot_be_screened() from None
    if (not allow_blank and not decoded.strip()) or any(
        ord(char) < 32 and char not in "\n\r\t\f" for char in decoded
    ):
        raise upload_cannot_be_screened()
    require_credential_free(decoded)


def screen_chat_upload(
    path: Path, *, filename: str, pdf_max_pages: int, max_chars: int,
    max_archive_files: int, max_archive_bytes: int,
) -> None:
    """Screen bounded, readable uploads without creating durable scan artefacts."""
    require_credential_free(filename)
    suffix = path.suffix.lower()
    try:
        if suffix in {".zip", ".docx", ".xlsx"}:
            # Inspect every member rather than treating a file preview as a full scan.
            # Opaque/binary entries are not accepted into ordinary chat uploads.
            with ZipFile(path) as archive:
                members = [part for part in archive.infolist() if not part.is_dir()]
                if not 0 < len(members) <= max_archive_files:
                    raise upload_cannot_be_screened()
                # The ZIP directory's declared byte count is not trusted: consume
                # each member through EOF, enforce the actual decompressed-byte
                # cap as bytes arrive, and reject any member whose actual length
                # or CRC disagrees with its metadata before admitting the archive.
                member_limit = min(max_archive_bytes, 4 * 1024 * 1024)
                total_limit = min(max_archive_bytes, 16 * 1024 * 1024)
                decompressed_total = 0
                screened: list = []
                for part in members:
                    data, total = _read_member_bounded(
                        archive,
                        part,
                        member_limit=member_limit,
                        remaining_limit=total_limit - decompressed_total,
                    )
                    decompressed_total += total
                    screened.append((part, data))
                for part, data in screened:
                    require_credential_free(part.filename)
                    if part.flag_bits & 1 or Path(part.filename).suffix.lower() in {
                        ".svg", ".zip", ".docx", ".xlsx", ".pdf",
                    }:
                        raise upload_cannot_be_screened()
                    _screen_utf8(data, allow_blank=True)
            if suffix != ".zip":
                extracted = extract_text_with_metadata(path, max_chars=max_chars)
                if extracted.truncated or not extracted.text.strip():
                    raise upload_cannot_be_screened()
                require_credential_free(extracted.text)
            return

        if suffix != ".pdf":
            if suffix == ".svg":
                raise upload_cannot_be_screened()
            _screen_utf8(path.read_bytes())
            return

        # Do not treat a partial text extraction or a PDF with opaque content as a scan.
        from pypdf import PdfReader

        reader = PdfReader(path)
        if reader.is_encrypted or not 0 < len(reader.pages) <= pdf_max_pages:
            raise upload_cannot_be_screened()
        root = reader.root_object
        if any(key in root for key in ("/AcroForm", "/Names", "/Metadata", "/AF", "/OpenAction", "/AA")):
            raise upload_cannot_be_screened()
        require_credential_free(*(str(value) for value in (reader.metadata or {}).values()))
        count = 0
        for page in reader.pages:
            if any(key in page for key in ("/Annots", "/Metadata", "/AF", "/AA")) or len(page.images):
                raise upload_cannot_be_screened()
            text = page.extract_text() or ""
            count += len(text)
            if not text.strip() or count > max_chars:
                raise upload_cannot_be_screened()
            require_credential_free(text)
    except HTTPException:
        raise
    except Exception:
        # Parser failures never reflect or log the user's uploaded contents.
        raise upload_cannot_be_screened() from None
