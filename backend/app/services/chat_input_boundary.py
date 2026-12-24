"""First-party HIVE chat and upload boundary. No raw findings leave this module."""

from __future__ import annotations

import re
from pathlib import Path

from fastapi import HTTPException

_CREDENTIAL_PATTERNS = (
    re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{26,}|sk-[A-Za-z0-9_-]{24,})\b"),
    re.compile(r"\bcfut_[A-Za-z0-9_-]{40,}\b"),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{18,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\b[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@", re.IGNORECASE),
)
_AUTH = re.compile(r"\b(?:Bearer|Basic)\s+([A-Za-z0-9_./+=~-]{12,})", re.IGNORECASE)
_SAFE_PLACEHOLDER = re.compile(
    r"(?i)^(?:redacted|placeholder|replace[_-]?me|change[_-]?me|example|your[_-](?:api[_-]key|access[_-]token|token|password|secret))$"
)
_ASSIGNMENT_SEPARATOR = re.compile(r"[:=]")
_LABEL_VARIANTS = frozenset(
    {left + glue + right for left, right in (
        ("api", "key"), ("access", "token"), ("auth", "token"), ("service", "token"),
        ("client", "secret"), ("private", "key"), ("secret", "key"),
    ) for glue in ("", "_", "-")}
    | {"password", "passwd"}
)
_LABEL_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")
_VALUE_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_!#$%&*+./=@~-")
_REFERENCE_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
_REFERENCE_SUFFIXES = {"KEY", "TOKEN", "SECRET", "PASSWORD"}


def _is_reference_name(value: str) -> bool:
    # Parse whole underscore-delimited components in a single direction.
    stem, separator, suffix = value.rpartition("_")
    return bool(
        separator and suffix in _REFERENCE_SUFFIXES and stem and "A" <= stem[0] <= "Z"
        and all(part and set(part) <= _REFERENCE_CHARS for part in stem.split("_"))
    )


def _is_credential_label(label: str) -> bool:
    label = label.lower()
    if label in _LABEL_VARIANTS:
        return True
    # Preserve the single alphanumeric prefix convention, plus the original
    # word-boundary match after a hyphen.
    prefix, glue, end = label.partition("_")
    return (
        bool(glue and end in _LABEL_VARIANTS and prefix and "a" <= prefix[0] <= "z" and prefix.isalnum())
        or any(label.endswith("-" + candidate) for candidate in _LABEL_VARIANTS)
    )


def _literal_has_material(text: str) -> bool:
    # Start at real separators, then inspect the nearby label and value. Do
    # not restart a backtracking expression at every possible label position.
    value_run_end = 0
    for separator in _ASSIGNMENT_SEPARATOR.finditer(text):
        end = separator.start()
        while end and text[end - 1].isspace():
            end -= 1
        if end and text[end - 1] in "\"'":
            end -= 1
        start = end
        while start and text[start - 1] in _LABEL_CHARS:
            start -= 1
        if start and text[start - 1].isalnum():
            continue
        if not _is_credential_label(text[start:end]):
            continue
        first = separator.end()
        while first < len(text) and text[first].isspace():
            first += 1
        if first < len(text) and text[first] in "\"'":
            first += 1
        last = max(first, value_run_end)
        while last < len(text) and text[last] in _VALUE_CHARS:
            last += 1
        value_run_end = last
        if last - first < 8 or (last < len(text) and not (text[last].isspace() or text[last] in "\"',;}]")):
            continue
        value = text[first:last]
        if not (_SAFE_PLACEHOLDER.fullmatch(value) or _is_reference_name(value)):
            return True
    return False


def _header_has_material(value: str) -> bool:
    # A matched Bearer/Basic value is credential material regardless of its
    # alphabet. Only explicitly recognized safe placeholders are exempt.
    return not _SAFE_PLACEHOLDER.match(value)


def require_credential_free(*texts: str) -> None:
    """Reject recognisable credentials with a fixed, non-reflective error."""
    for text in texts:
        if any(pattern.search(text) for pattern in _CREDENTIAL_PATTERNS) or any(
            _header_has_material(value) for value in _AUTH.findall(text)
        ) or _literal_has_material(text):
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
            "message": "HIVE could not screen the complete upload. Use redacted UTF-8 text or a text-only PDF. ZIP and Office archives are not accepted in ordinary chat.",
        },
    )


_ZIP_SUFFIXES = {".zip", ".docx", ".xlsx", ".pptx", ".odt", ".ods", ".epub"}
_ZIP_SIGNATURES = {b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"}


def _screen_utf8(data: bytes) -> None:
    try:
        decoded = data.decode("utf-8-sig")
    except UnicodeError:
        raise upload_cannot_be_screened() from None
    if not decoded.strip() or any(
        ord(char) < 32 and char not in "\n\r\t\f" for char in decoded
    ):
        raise upload_cannot_be_screened()
    require_credential_free(decoded)


def screen_chat_upload(
    path: Path, *, filename: str, pdf_max_pages: int, max_chars: int,
) -> None:
    """Screen bounded, readable uploads without creating durable scan artefacts."""
    require_credential_free(filename)
    suffix = Path(filename).suffix.lower()
    try:
        # Do not use ZIP directory sizes to conclude that the decompressor
        # examined all member content. Restrict new uploads until complete
        # archive validation is independently established.
        with path.open("rb") as source:
            signature = source.read(4)
        if suffix in _ZIP_SUFFIXES or signature in _ZIP_SIGNATURES:
            raise upload_cannot_be_screened()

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
