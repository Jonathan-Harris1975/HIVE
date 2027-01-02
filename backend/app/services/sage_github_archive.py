"""Bounded exact-main GitHub ZIP transport via an independent SAGE role."""
from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass

import httpx

from app.core.governed_repositories import DEFAULT_GITHUB_SOURCES
from app.services import sage_github_read

ENDPOINT = "https://sage.jonathan-harris.online/v1/egress/hive/github/archive"
MAX_BYTES = 100 * 1024 * 1024
SHA = re.compile(r"[0-9a-f]{40}")
TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}")


def selected(settings) -> bool:
    return bool(getattr(settings, "hive_github_archive_egress_enabled", False))


def configured(settings) -> bool:
    if not selected(settings):
        return bool(getattr(settings, "github_token", "")) and not sage_github_read.selected(settings)
    value = settings.hive_github_archive_egress_token.get_secret_value()
    return not settings.github_token and bool(TOKEN.fullmatch(value)) and value not in {
        settings.github_token, settings.admin_bearer_token, settings.aims_api_key,
        settings.rams_api_key, settings.d1_api_key, settings.openrouter_api_key,
        settings.hive_github_egress_caller_token.get_secret_value(),
        settings.hive_github_read_egress_token.get_secret_value(),
        settings.hive_d1_egress_token.get_secret_value(),
        settings.hive_openrouter_egress_token.get_secret_value(),
        settings.hive_r2_egress_read_token.get_secret_value(),
        settings.hive_r2_egress_write_token.get_secret_value(),
    }


@dataclass(frozen=True)
class VerifiedGitHubArchive:
    content: bytes
    repository: str
    revision: str


async def download_verified(settings, repository: str, *, transport=None) -> VerifiedGitHubArchive:
    if not configured(settings) or not selected(settings):
        raise RuntimeError("SAGE GitHub archive identity is unavailable")
    if repository not in DEFAULT_GITHUB_SOURCES.values() or settings.repository_github_branch.strip() not in {"", "main"}:
        raise ValueError("Archive target outside exact governed main scope")
    limit = min(MAX_BYTES, max(1, int(settings.max_upload_bytes)))
    data = bytearray()
    async with httpx.AsyncClient(timeout=float(settings.repository_github_download_timeout_seconds),
                                 transport=transport, follow_redirects=False, trust_env=False) as client:
        async with client.stream("POST", ENDPOINT, headers={
            "Authorization": "Bearer " + settings.hive_github_archive_egress_token.get_secret_value(),
            "Content-Type": "application/json",
        }, json={"repository": repository, "branch": "main", "max_bytes": limit}) as response:
            if (response.status_code != 200 or response.headers.get("X-SAGE-GitHub-Archive-Contract") != "hive-github-archive-v1"
                    or response.headers.get("X-SAGE-GitHub-Archive-Repository") != repository
                    or response.headers.get("Content-Type", "").partition(";")[0] != "application/zip"):
                raise RuntimeError("SAGE GitHub archive receipt unavailable")
            revision = response.headers.get("X-SAGE-GitHub-Archive-Revision", "")
            if not SHA.fullmatch(revision):
                raise RuntimeError("SAGE GitHub archive revision unavailable")
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > limit:
                    raise ValueError("SAGE GitHub archive exceeds bounded upload size")
    # Git archive stores the commit ID in ZIP comments. Require this exact
    # independently readable source receipt before handing bytes to ingestion.
    # A valid but differently encoded archive remains an acceptance blocker.
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if archive.comment != revision.encode("ascii"):
                raise ValueError("ZIP commit identity mismatch")
            files = archive.infolist()
            if not files or len(files) > settings.max_zip_files or sum(item.file_size for item in files) > settings.max_zip_uncompressed_bytes:
                raise ValueError("ZIP extraction bounds exceeded")
    except (zipfile.BadZipFile, OSError) as exc:
        raise ValueError("Invalid SAGE GitHub archive") from exc
    return VerifiedGitHubArchive(bytes(data), repository, revision)


async def download(settings, repository: str, *, transport=None) -> bytes:
    """Compatibility bytes-only helper; ordinary refresh retains the receipt."""
    return (await download_verified(settings, repository, transport=transport)).content
