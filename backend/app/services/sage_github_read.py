"""Exact named read-only GitHub REST contracts through SAGE.

Local URL parsing translates only existing known call shapes. No URL, query
string, provider credential, owner identity token or arbitrary path crosses SAGE.
"""
from __future__ import annotations

import json
import re
from contextlib import contextmanager
from typing import TypedDict
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx

from app.core.governed_repositories import DEFAULT_GITHUB_SOURCES

ENDPOINT = "https://sage.jonathan-harris.online/v1/egress/hive/github/read"
REPOS = frozenset(DEFAULT_GITHUB_SOURCES.values())
TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}")
SHA = re.compile(r"[0-9a-f]{40}")
MAX_RESPONSE = 8 * 1024 * 1024


def selected(settings) -> bool:
    return bool(getattr(settings, "hive_github_read_egress_enabled", False))


def token(settings) -> str:
    return settings.hive_github_read_egress_token.get_secret_value() if selected(settings) else str(getattr(settings, "github_token", "") or "").strip()


def configured(settings) -> bool:
    value = token(settings)
    if not selected(settings):
        return bool(value)
    return not settings.github_token and bool(TOKEN.fullmatch(value)) and value not in {
        settings.github_token, settings.admin_bearer_token, settings.d1_api_key,
        settings.openrouter_api_key, settings.aims_api_key, settings.rams_api_key,
        settings.hive_github_egress_caller_token.get_secret_value(),
        settings.hive_openrouter_egress_token.get_secret_value(),
        settings.hive_r2_egress_read_token.get_secret_value(),
        settings.hive_r2_egress_write_token.get_secret_value(),
        settings.hive_d1_egress_token.get_secret_value(),
    }


class ClientOptions(TypedDict, total=False):
    trust_env: bool
    follow_redirects: bool


def options(settings) -> ClientOptions:
    return {"trust_env": False, "follow_redirects": False} if selected(settings) else {}


def _number(v: str, maximum: int) -> int:
    if not re.fullmatch(r"[1-9][0-9]{0,15}", v) or not 1 <= int(v) <= maximum:
        raise ValueError("GitHub number outside bounded scope")
    return int(v)


def _page(q: dict[str, str], max_page: int = 10) -> int:
    return _number(q.get("page", "1"), max_page)


def operation(url: str, params=None) -> dict:
    u = urlsplit(str(url))
    if u.scheme != "https" or u.netloc != "api.github.com" or u.fragment or "%" in u.path:
        raise ValueError("Unapproved GitHub origin")
    query = parse_qsl(u.query, keep_blank_values=True, strict_parsing=True)
    if params is not None:
        if query:
            raise ValueError("Ambiguous GitHub query")
        query = [(str(k), str(v)) for k, v in params.items()]
    if len(dict(query)) != len(query):
        raise ValueError("Duplicate GitHub filters")
    q = dict(query)
    p = u.path.split("/")
    if p == ["", "rate_limit"] and not q:
        return {"operation": "rate_limit"}
    if len(p) < 4 or p[:2] != ["", "repos"]:
        raise ValueError("Unapproved GitHub path")
    repository = "/".join(p[2:4])
    if repository not in REPOS:
        raise ValueError("Unapproved GitHub repository")
    tail = p[4:]
    out = {"repository": repository}
    if not tail and not q:
        return {**out, "operation": "repository"}
    if tail == ["pulls"]:
        if q == {"state": "all", "sort": "updated", "direction": "desc", "per_page": "12"}:
            return {**out, "operation": "recent_pulls"}
        if set(q) == {"state", "per_page", "page"} and q["state"] == "open" and q["per_page"] == "100":
            return {**out, "operation": "open_pulls", "page": _page(q)}
    if len(tail) in {2, 3} and tail[0] == "pulls":
        number = _number(tail[1], 2**31 - 1)
        if len(tail) == 2 and not q:
            return {**out, "operation": "pull", "number": number}
        if len(tail) == 3 and tail[2] in {"files", "reviews"} and set(q) == {"per_page", "page"} and q["per_page"] == "100":
            return {**out, "operation": "pull_" + tail[2], "number": number, "page": _page(q)}
    if len(tail) == 3 and tail[0] == "issues" and tail[2] == "comments" and set(q) == {"per_page", "page"} and q["per_page"] == "100":
        return {**out, "operation": "pull_comments", "number": _number(tail[1], 2**31 - 1), "page": _page(q)}
    if tail == ["commits"] and q == {"per_page": "1"}:
        return {**out, "operation": "latest_commit"}
    if len(tail) == 2 and tail[0] == "commits" and (tail[1] == "main" or SHA.fullmatch(tail[1])) and not q:
        return {**out, "operation": "commit", "revision": tail[1]}
    if len(tail) == 3 and tail[0] == "commits" and SHA.fullmatch(tail[1]):
        if tail[2] == "status" and not q:
            return {**out, "operation": "commit_status", "revision": tail[1]}
        if tail[2] == "check-runs" and set(q) in ({"per_page", "page"}, {"filter", "per_page", "page"}) and q["per_page"] == "100" and q.get("filter", "latest") == "latest":
            return {**out, "operation": "check_runs", "revision": tail[1], "page": _page(q)}
    if tail == ["actions", "workflows"] and q == {"per_page": "100"}:
        return {**out, "operation": "workflows"}
    if tail == ["actions", "runs"] or (len(tail) == 4 and tail[:2] == ["actions", "workflows"] and tail[3] == "runs"):
        workflow = _number(tail[2], 2**53 - 1) if len(tail) == 4 else None
        if set(q) in ({"branch", "head_sha", "per_page"}, {"branch", "head_sha", "per_page", "page"}) and q["branch"] == "main" and SHA.fullmatch(q["head_sha"]) and q["per_page"] == "100":
            return {**out, "operation": "workflow_runs" if workflow else "runs", "revision": q["head_sha"], "page": _page(q), **({"workflow": workflow} if workflow else {})}
        if repository == "Jonathan-Harris1975/RAMS" and workflow in {272592474, 297675863, 462843446} and set(q) == {"branch", "status", "created", "per_page", "page"} and q["branch"] == "main" and q["status"] == "completed" and q["per_page"] == "100" and re.fullmatch(r">=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", q["created"]):
            return {**out, "operation": "rams_completed_runs", "workflow": workflow, "created_after": q["created"][2:], "page": _page(q, 5)}
    raise ValueError("GitHub operation is outside the read-only registry")


def _project(response: httpx.Response, payload: dict, url: str, params, raw: bytes) -> httpx.Response:
    if response.headers.get("X-SAGE-GitHub-Contract") != "hive-github-read-v1" or response.is_redirect:
        raise httpx.HTTPError("SAGE GitHub response not verified")
    request = httpx.Request("GET", url, params=params)
    if response.status_code != 200:
        retry = response.headers.get("Retry-After", "")
        headers = {"Retry-After": retry} if re.fullmatch(r"\d{1,6}", retry) else {}
        return httpx.Response(response.status_code, request=request, headers=headers, json={"message": "GitHub receipt unavailable"})
    try:
        receipt = json.loads(raw)
        if (not isinstance(receipt, dict) or receipt.get("ok") is not True or receipt.get("operation") != payload["operation"]
                or receipt.get("repository") != payload.get("repository") or "result" not in receipt
                or type(receipt.get("has_next")) is not bool):
            raise ValueError("receipt")
        headers = {}
        if receipt["has_next"]:
            u = urlsplit(str(url))
            query = dict(parse_qsl(u.query)) if params is None else dict(params)
            page = payload.get("page", 1)
            query["page"] = str(page + 1)
            synthetic = f"https://api.github.com{u.path}?{urlencode(query)}"
            headers["Link"] = f'<{synthetic}>; rel="next"'
        return httpx.Response(200, request=request, json=receipt["result"], headers=headers)
    except (ValueError, TypeError):
        raise httpx.HTTPError("Invalid SAGE GitHub receipt") from None


class AsyncRead:
    def __init__(self, client, settings):
        self.inner, self.settings = client, settings

    async def get(self, url, *, params=None, **kwargs):
        if not configured(self.settings):
            raise httpx.HTTPError("SAGE GitHub read unconfigured")
        try:
            payload = operation(url, params)
        except ValueError as exc:
            raise httpx.HTTPError("GitHub read not approved") from exc
        async with self.inner.stream("POST", ENDPOINT, headers={
            "Authorization": "Bearer " + token(self.settings), "Content-Type": "application/json"},
            json=payload, follow_redirects=False) as response:
            raw = bytearray()
            async for chunk in response.aiter_bytes():
                raw.extend(chunk)
                if len(raw) > MAX_RESPONSE:
                    raise httpx.HTTPError("SAGE GitHub response bound exceeded")
            return _project(response, payload, url, params, raw)


class SyncRead:
    def __init__(self, client, settings):
        self.inner, self.settings = client, settings

    def get(self, url, *, params=None, **kwargs):
        if not configured(self.settings):
            raise httpx.HTTPError("SAGE GitHub read unconfigured")
        try:
            payload = operation(url, params)
        except ValueError as exc:
            raise httpx.HTTPError("GitHub read not approved") from exc
        with self.inner.stream("POST", ENDPOINT, headers={
            "Authorization": "Bearer " + token(self.settings), "Content-Type": "application/json"},
            json=payload, follow_redirects=False) as response:
            raw = bytearray()
            for chunk in response.iter_bytes():
                raw.extend(chunk)
                if len(raw) > MAX_RESPONSE:
                    raise httpx.HTTPError("SAGE GitHub response bound exceeded")
            return _project(response, payload, url, params, raw)

    @contextmanager
    def stream(self, method, url, *, params=None, **kwargs):
        if method != "GET":
            raise httpx.HTTPError("Unapproved GitHub method")
        response = self.get(url, params=params, **kwargs)
        try:
            yield response
        finally:
            response.close()


def wrap_async(settings, client):
    return AsyncRead(client, settings) if selected(settings) else client


def wrap_sync(settings, client):
    return SyncRead(client, settings) if selected(settings) else client
