"""Fail-closed outbound claim client for an already verified owner export permit."""

from contextlib import closing
import http.client
import json
import os
import re
import ssl
import time

PATH = "/v1/export-claims"
MAX = 1024
TIMEOUT = 8.0
MAX_BYTES = 34603008
ID = re.compile(r"[a-f0-9]{32}\Z")
SHA = re.compile(r"[a-f0-9]{64}\Z")
TOKEN = re.compile(r"[a-zA-Z0-9_-]{43,86}\Z")
HEADER_CREDENTIAL = re.compile(r"[!-~]{12,256}\Z")
HOST = re.compile(r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
                  r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
META = frozenset({"instance", "grant", "object_id", "sha256", "size_bytes", "issued_at", "expires_at"})
PERMIT = META | {"version", "action"}
EXPECTED = META - {"issued_at", "expires_at"}


class ClaimDenied(Exception):
    """No usable claim receipt. No retry or fallback is permitted."""


def demand(value):
    if not value:
        raise ClaimDenied("durable vault export claim unavailable or denied")


def matches(rule, value):
    return isinstance(value, str) and rule.fullmatch(value) is not None


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def build(permit, env):
    demand(env.get("HIVE_VAULT_EXPORT_CLAIMS_ENABLED") == "1" and
           env.get("HIVE_VAULT_ROLE") == "export")
    instance = env.get("HIVE_VAULT_INSTANCE")
    host = env.get("HIVE_VAULT_EXPORT_CLAIM_HOST")
    bearer = env.get("HIVE_VAULT_EXPORT_CALLER_TOKEN")
    client_id = env.get("HIVE_VAULT_EXPORT_ACCESS_CLIENT_ID")
    client_secret = env.get("HIVE_VAULT_EXPORT_ACCESS_CLIENT_SECRET")
    demand(matches(ID, instance) and matches(HOST, host) and
           not host.endswith((".workers.dev", ".pages.dev")) and
           host not in {"workers.dev", "pages.dev"} and matches(TOKEN, bearer) and
           matches(HEADER_CREDENTIAL, client_id) and matches(HEADER_CREDENTIAL, client_secret))
    demand(isinstance(permit, dict) and set(permit) == PERMIT and
           type(permit["version"]) is int and permit["version"] == 1 and
           permit["action"] == "export-ciphertext" and permit["instance"] == instance and
           matches(ID, permit["grant"]) and matches(ID, permit["object_id"]) and
           matches(SHA, permit["sha256"]) and type(permit["size_bytes"]) is int and
           1 <= permit["size_bytes"] <= MAX_BYTES and
           type(permit["issued_at"]) is int and type(permit["expires_at"]) is int and
           0 < permit["issued_at"] < permit["expires_at"] < 2**53 and
           permit["expires_at"] - permit["issued_at"] <= 600)
    metadata = {field: permit[field] for field in META}
    return host, metadata, {
        "Authorization": "Bearer " + bearer,
        "CF-Access-Client-Id": client_id,
        "CF-Access-Client-Secret": client_secret,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "Connection": "close",
    }


def response_receipt(raw, metadata):
    demand(isinstance(raw, bytes) and 0 < len(raw) <= MAX)
    expected, received = {field: metadata[field] for field in EXPECTED}, json.loads(raw)
    demand(isinstance(received, dict) and set(received) == EXPECTED | {"claimed_at"} and
           type(received["claimed_at"]) is int and type(received["size_bytes"]) is int and
           metadata["issued_at"] <= received["claimed_at"] < metadata["expires_at"] and
           all(received[field] == value for field, value in expected.items()) and
           encode(received) == raw)
    return received


def _exchange(host, headers, data):
    deadline = time.monotonic() + TIMEOUT
    # Trusted CA HTTPS only, default port, no proxy, redirect, or retry.
    with closing(http.client.HTTPSConnection(
        host, 443, timeout=TIMEOUT, context=ssl.create_default_context()
    )) as conn:
        conn.connect()
        stream = conn.sock

        def limit():
            remaining = deadline - time.monotonic()
            demand(remaining > 0 and stream is not None)
            stream.settimeout(remaining)

        limit()
        conn.request("POST", PATH, body=data, headers={**headers, "Content-Length": str(len(data))})
        limit()
        response = conn.getresponse()
        try:
            demand(response.status == 201)
            fields = response.headers
            demand(fields.get_all("Content-Type", []) == ["application/json"] and
                   not fields.get_all("Content-Encoding", []) and
                   not fields.get_all("Transfer-Encoding", []) and
                   fields.get_all("Cache-Control", []) == ["no-store"])
            sizes = fields.get_all("Content-Length", [])
            demand(len(sizes) == 1 and re.fullmatch(r"[1-9][0-9]{0,3}\Z", sizes[0]))
            size = int(sizes[0])
            demand(0 < size <= MAX)
            raw = bytearray()
            while len(raw) < size:
                limit()
                part = response.read1(size - len(raw))
                demand(bool(part))
                raw += part
            demand(time.monotonic() <= deadline)
            return bytes(raw)
        finally:
            response.close()


def claim_verified(permit, *, env=None, exchange=_exchange):
    """Call only after binary owner signature and exact ciphertext checks.

    Authentication is the dedicated export role credential, not evidence of the
    human signature. Live supervisor must pin the caller/credential and must
    invoke this function only after verifying the owner-signed permit. Do not
    call with transport, input producer, chat, or browser credentials. On error
    the server may have committed; deny staging without any automatic retry.
    """
    try:
        host, meta, headers = build(permit, os.environ if env is None else env)
        return response_receipt(exchange(host, headers, encode(meta)), meta)
    except (ClaimDenied, KeyError, TypeError, ValueError, OverflowError, RecursionError,
            OSError, http.client.HTTPException):
        raise ClaimDenied("durable vault export claim unavailable or denied") from None
