#!/usr/bin/env python3
"""Create a bounded historical weekly projection; never rewrite source evidence."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
from app.services.lifecycle_reports import (  # noqa: E402
    REPOSITORIES, WEEKLY_REPORT_MAX_BYTES, _compact_weekly_report, _with_autonomy_measurement,
)
from r2_evidence_store import _signed_request  # noqa: E402

MAX_HISTORICAL_BYTES = 128 * 1024 * 1024


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def source_key(period: str, *, today: dt.date | None = None) -> str:
    match = re.fullmatch(r"(20\d{2})-W(\d{2})", period)
    if not match:
        raise ValueError("Exact ISO week required")
    date = dt.date.fromisocalendar(int(match[1]), int(match[2]), 1)
    current = today or dt.datetime.now(dt.timezone.utc).date()
    if date + dt.timedelta(days=7) > current:
        raise ValueError("Only completed historical weeks may be compacted")
    return f"reports/weekly/{period}.json"


def build_projection(raw: bytes, key: str, etag: str) -> bytes:
    if not WEEKLY_REPORT_MAX_BYTES < len(raw) <= MAX_HISTORICAL_BYTES or not etag:
        raise ValueError("Expected a bounded oversized source with an object identity")
    report = json.loads(raw)
    period = key.removeprefix("reports/weekly/").removesuffix(".json")
    year, week = int(period[:4]), int(period[-2:])
    if (not isinstance(report, dict) or report.get("report_id") != f"weekly-{period}"
            or report.get("period") != {"iso_year": year, "iso_week": week}
            or report.get("scope") != "current_heads_at_observation"):
        raise ValueError("Source identity mismatch")
    rows = report.get("repositories")
    ledger = report.get("maintenance_ledger")
    original = report.get("maintenance_autonomy")
    if (not isinstance(rows, list) or len(rows) != len(REPOSITORIES)
            or any(not isinstance(row, dict) for row in rows)
            or {row.get("repository") for row in rows} != set(REPOSITORIES)
            or not isinstance(ledger, dict) or ledger.get("schema_version") != 1
            or not isinstance(ledger.get("events"), list) or not isinstance(original, dict)):
        raise ValueError("Complete historical report structure required")
    calculated = _with_autonomy_measurement(report)
    # Recompute only against the original ledger and original observation time;
    # no current GitHub heads or newly observed events enter this historical report.
    if {k: v for k, v in original.items() if k != "operations"} != {
            k: v for k, v in calculated["maintenance_autonomy"].items() if k != "operations"}:
        raise ValueError("Historical measurement differs from its original recorded summary")
    compact = _compact_weekly_report(calculated)
    compact["historical_source"] = {"key": key, "etag": etag, "size": len(raw),
                                    "sha256": hashlib.sha256(raw).hexdigest()}
    body = (json.dumps(compact, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()
    if len(body) > WEEKLY_REPORT_MAX_BYTES:
        raise ValueError("Historical projection exceeds reader bound")
    return body


def migrate(period: str) -> dict:
    key = source_key(period)
    account = os.environ.get("R2_ACCOUNT_ID", "")
    if not re.fullmatch(r"[0-9a-f]{32}", account):
        raise ValueError("Existing R2 account identifier required")
    root = f"https://{account}.r2.cloudflarestorage.com/hive-repositories/"
    opener = urllib.request.build_opener(NoRedirect())
    with opener.open(_signed_request("GET", root + key, b""), timeout=90) as response:
        size = int(response.headers.get("Content-Length", "0"))
        etag = response.headers.get("ETag", "").strip('"')
        if not WEEKLY_REPORT_MAX_BYTES < size <= MAX_HISTORICAL_BYTES or not etag:
            raise ValueError("Source size or identity is outside the migration contract")
        raw = response.read(MAX_HISTORICAL_BYTES + 1)
        if len(raw) != size:
            raise ValueError("Incomplete source response")
    body = build_projection(raw, key, etag)
    with opener.open(_signed_request("HEAD", root + key, b""), timeout=45) as response:
        if (response.headers.get("ETag", "").strip('"') != etag
                or int(response.headers.get("Content-Length", "0")) != size):
            raise ValueError("Historical source changed during projection")
    destination = root + key[:-5] + ".compact.json"
    try:
        with opener.open(_signed_request("PUT", destination, body, "application/json", create_only=True), timeout=45) as response:
            if response.status not in (200, 201):
                raise RuntimeError("Historical projection write failed")
    except urllib.error.HTTPError as exc:
        if exc.code not in (409, 412):
            raise
    with opener.open(_signed_request("GET", destination, b""), timeout=45) as response:
        if response.read(WEEKLY_REPORT_MAX_BYTES + 1) != body:
            raise RuntimeError("Historical projection readback mismatch")
    return {"status": "verified", "period": period, "source_size": size, "projection_size": len(body)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("period")
    try:
        print(json.dumps(migrate(parser.parse_args().period)))
    except Exception as exc:
        # Diagnostics must never include a provider response, endpoint or credentials.
        safe_reasons = {
            "Existing R2 account identifier required", "Source size or identity is outside the migration contract",
            "Incomplete source response", "Historical source changed during projection",
            "Historical projection readback mismatch", "Historical projection exceeds reader bound",
            "Historical measurement differs from its original recorded summary", "Source identity mismatch",
            "Complete historical report structure required", "Expected a bounded oversized source with an object identity",
            "Only completed historical weeks may be compacted", "Exact ISO week required",
        }
        result: dict[str, str | int] = {"status": "held", "error_type": type(exc).__name__}
        if str(exc) in safe_reasons:
            result["reason"] = str(exc)
        if isinstance(exc, urllib.error.HTTPError):
            result["http_status"] = exc.code
        print(json.dumps(result), file=sys.stderr)
        raise SystemExit(1) from None
