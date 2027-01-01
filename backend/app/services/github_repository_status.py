"""Read a bounded window of recent PRs from the fixed governed GitHub estate."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from typing import Any

import httpx

from app.core.config import Settings
from app.services import sage_github_read
from app.core.governed_repositories import DEFAULT_GITHUB_SOURCES

PER_REPOSITORY_LIMIT = 12
REQUEST_DEADLINE_SECONDS = 6
_SHA = re.compile(r"[0-9a-fA-F]{40}")


def _timestamp(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("Invalid GitHub timestamp")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("GitHub timestamp requires a timezone")
    return parsed.astimezone(UTC).isoformat()


def _sha(value: Any) -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise ValueError("Invalid GitHub SHA")
    return value.lower()


def _pull_request(row: Any) -> dict[str, Any]:
    if not isinstance(row, dict) or not isinstance(row.get("head"), dict):
        raise ValueError("Unexpected GitHub pull request")
    number, title = row.get("number"), row.get("title")
    draft, github_state = row.get("draft"), row.get("state")
    if (type(number) is not int or not 1 <= number <= 2**31 - 1
            or not isinstance(title, str) or type(draft) is not bool
            or github_state not in ("open", "closed") or "merged_at" not in row):
        raise ValueError("Unexpected GitHub pull request")
    merged_at = _timestamp(row["merged_at"])
    if merged_at is not None:
        if github_state != "closed":
            raise ValueError("Conflicting GitHub merge evidence")
        state = "merged"
    elif github_state == "open" and draft:
        state = "draft"
    else:
        state = github_state
    # GitHub may populate merge_commit_sha with a test merge for an open PR.
    # A SHA alone is never evidence that a PR merged.
    merge_sha = row.get("merge_commit_sha") if state == "merged" else None
    return {
        "number": number,
        "title": title[:300],
        "head_sha": _sha(row["head"].get("sha")),
        "state": state,
        "merge_sha": _sha(merge_sha) if merge_sha is not None else None,
        "updated_at": _timestamp(row.get("updated_at")),
        "merged_at": merged_at,
    }


def _unavailable(repository_id: str, repository: str) -> dict[str, Any]:
    return {
        "repository_id": repository_id,
        "repository": repository,
        "observed_at": None,
        "status": "unavailable",
        "pull_requests": [],
    }


async def _observe(
    client: httpx.AsyncClient, token: str, repository_id: str, repository: str,
) -> dict[str, Any]:
    try:
        async with asyncio.timeout(REQUEST_DEADLINE_SECONDS):
            response = await client.get(
                f"https://api.github.com/repos/{repository}/pulls",
                params={"state": "all", "sort": "updated", "direction": "desc",
                        "per_page": PER_REPOSITORY_LIMIT},
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                    "User-Agent": "HIVE governed repository status",
                },
                follow_redirects=False,
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, list) or len(payload) > PER_REPOSITORY_LIMIT:
                raise ValueError("Unexpected GitHub pull request list")
            rows = [_pull_request(row) for row in payload]
            if len({row["number"] for row in rows}) != len(rows):
                raise ValueError("Duplicate GitHub pull requests")
    except (httpx.HTTPError, TimeoutError, ValueError, OverflowError):
        return _unavailable(repository_id, repository)
    return {
        "repository_id": repository_id,
        "repository": repository,
        "observed_at": datetime.now(UTC).isoformat(),
        "status": "observed",
        "pull_requests": rows,
    }


async def read_github_repository_status(
    settings: Settings, *, client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    token = sage_github_read.token(settings)
    sources = DEFAULT_GITHUB_SOURCES.items()
    if not sage_github_read.configured(settings):
        repositories = [_unavailable(repo_id, slug) for repo_id, slug in sources]
    else:
        async def collect(active_client: httpx.AsyncClient) -> list[dict[str, Any]]:
            return await asyncio.gather(*(
                _observe(sage_github_read.wrap_async(settings, active_client), token, repo_id, slug) for repo_id, slug in sources
            ))

        if client is not None:
            repositories = await collect(client)
        else:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(REQUEST_DEADLINE_SECONDS, connect=3),
                limits=httpx.Limits(max_connections=len(DEFAULT_GITHUB_SOURCES)),
                **sage_github_read.options(settings),
            ) as active_client:
                repositories = await collect(active_client)
    return {
        "ok": True,
        "scope": "recent_pull_requests",
        "per_repository_limit": PER_REPOSITORY_LIMIT,
        "repositories": repositories,
    }
