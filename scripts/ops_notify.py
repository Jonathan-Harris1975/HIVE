#!/usr/bin/env python3
"""Send a bounded operational event to the HIVE event inbox."""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from typing import Any


def _clean(name: str) -> str:
    value = os.getenv(name, "").strip()
    if value.startswith("{{") and "secret." in value:
        return ""
    return value


_SAGE_URL = "https://sage.jonathan-harris.online/v1/ops/events"
_SAGE_TYPES = {
    "ci_failed": ("github_actions", "HIVE GitHub Actions failed"),
    "weekend_orchestration_hold": ("github_actions", "HIVE weekend orchestration needs attention"),
    "kilo_repair_handoff_failed": ("github_actions", "HIVE Kilo repair handoff failed"),
    "deployment_failed": ("koyeb_deployment_watcher", "HIVE deployment failed"),
    "deployment_sustained_degradation": ("koyeb_deployment_watcher", "HIVE deployment sustained degradation"),
    "deployment_watch_timeout": ("koyeb_deployment_watcher", "HIVE deployment confirmation timed out"),
}
_SAFE_ID = re.compile(r"[A-Za-z0-9._:/+=-]{1,160}")
_SAFE_SHA = re.compile(r"[a-fA-F0-9]{40}")
_SAGE_TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _safe_id(value):
    return value if isinstance(value, str) and _SAFE_ID.fullmatch(value) else None


def _sage_payload(event: dict[str, Any]) -> dict[str, Any] | None:
    mapping = _SAGE_TYPES.get(event.get("event_type")) if isinstance(event.get("event_type"), str) else None
    event_id = _safe_id(event.get("event_id"))
    if not mapping or event.get("service") != "HIVE" or event.get("source") != mapping[0] or not event_id:
        return None
    # Do not send arbitrary provider or workflow response strings. Keep the exact
    # event identity; project only fixed safe titles and known bounded metadata.
    source, title = mapping
    if source == "github_actions":
        exact_ids = {
            "ci_failed": r"github:Jonathan-Harris1975/HIVE:[0-9]{1,24}:[0-9]{1,12}",
            "weekend_orchestration_hold": r"github:Jonathan-Harris1975/HIVE:weekend:[0-9]{1,24}:[0-9]{1,12}",
            "kilo_repair_handoff_failed": r"hive-kilo-repair:[0-9]{1,24}",
        }
        if not re.fullmatch(exact_ids[event["event_type"]], event_id, re.IGNORECASE):
            return None
    elif event["event_type"] == "deployment_watch_timeout":
        if not re.fullmatch(r"koyeb:HIVE:timeout:[0-9]{1,24}", event_id, re.IGNORECASE):
            return None
    elif not re.fullmatch(r"koyeb:HIVE:[a-fA-F0-9]{8}-(?:[a-fA-F0-9]{4}-){3}[a-fA-F0-9]{12}", event_id, re.IGNORECASE):
        return None
    release = event.get("release_id")
    run_id = os.getenv("GITHUB_RUN_ID", "")
    run_attempt = os.getenv("GITHUB_RUN_ATTEMPT", "")
    details = event.get("details") if isinstance(event.get("details"), dict) else {}
    projected = {"repository": "Jonathan-Harris1975/HIVE"}
    if run_id.isdecimal():
        projected["runId"] = run_id[:24]
    if run_attempt.isdecimal():
        projected["runAttempt"] = run_attempt[:12]
    if source == "koyeb_deployment_watcher":
        deployment = _safe_id(details.get("deploymentId"))
        if deployment and (re.fullmatch(r"[a-fA-F0-9-]{36}", deployment) or deployment == "not-found"):
            projected["deploymentId"] = deployment
        status = details.get("status")
        if status in ("failed", "error", "degraded", "unhealthy", "pending", "starting", "scheduled", "stopped", "unknown"):
            projected["status"] = status
    return {
        "event_id": event_id, "source": source, "service": "HIVE",
        "environment": "production",
        "occurred_at": datetime.now(UTC).isoformat(),
        "event_type": event["event_type"], "title": title, "summary": title,
        "severity": "critical" if event.get("severity") == "critical" else "warning",
        "status": "open" if event["event_type"] in ("weekend_orchestration_hold", "kilo_repair_handoff_failed") else "failed",
        "release_id": release.lower() if isinstance(release, str) and _SAFE_SHA.fullmatch(release) else None,
        "url": f"https://github.com/Jonathan-Harris1975/HIVE/actions/runs/{projected['runId']}" if "runId" in projected else None,
        "details": projected,
    }


def _send_sage_event(event: dict[str, Any]) -> bool:
    token = _clean("OPS_EVENT_GITHUB_TOKEN")
    payload = _sage_payload(event)
    if not _SAGE_TOKEN.fullmatch(token) or payload is None:
        print("SAGE GitHub event configuration or identity invalid; held.", file=sys.stderr)
        return False
    request = urllib.request.Request(
        _SAGE_URL, data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        method="POST", headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
        "User-Agent": "HIVE-github-sage-event/1.0"},
    )
    try:
        try:
            timeout = min(8.0, max(1.0, float(os.getenv("OPS_ALERT_TIMEOUT_SECONDS", "8"))))
        except ValueError:
            timeout = 8.0
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=timeout) as response:
            if response.status != 202:
                return False
            raw = response.read(8193)
            if len(raw) > 8192:
                return False
            receipt = json.loads(raw)
            accepted = (
                isinstance(receipt, dict) and receipt.get("ok") is True
                and receipt.get("accepted") is True and receipt.get("persisted") is True
                and isinstance(receipt.get("event"), dict)
                and receipt["event"].get("event_id") == payload["event_id"]
            )
            print("SAGE GitHub operational event accepted." if accepted else "SAGE GitHub receipt unverified.")
            return accepted
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, ValueError):
        print("SAGE GitHub operational event not confirmed; held.", file=sys.stderr)
        return False


def send_event(event: dict[str, Any]) -> bool:
    if os.getenv("OPS_EVENT_GITHUB_SAGE_ENABLED", "").strip() == "true":
        return _send_sage_event(event)  # No legacy fallback in selected mode.
    url = _clean("OPS_ALERT_WEBHOOK_URL")
    token = _clean("OPS_ALERT_WEBHOOK_TOKEN")
    if not url or not token:
        print("Operational alert webhook is not configured; skipping.")
        return False
    payload = {
        "environment": "production",
        "occurred_at": datetime.now(UTC).isoformat(),
        **event,
    }
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "User-Agent": "HIVE-ecosystem-deployment-watcher/1.0",
    }
    timeout = float(os.getenv("OPS_ALERT_TIMEOUT_SECONDS", "8"))
    for attempt in range(3):
        request = urllib.request.Request(url, data=body, method="POST", headers=headers)
        retry_after = None
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                ok = 200 <= response.status < 300
                print(f"Operational event delivery status: {response.status}")
                if ok:
                    return True
                failure = f"HTTP {response.status}"
                retryable = False
        except urllib.error.HTTPError as exc:
            retryable = exc.code == 429 or exc.code >= 500
            failure = f"HTTP {exc.code}"
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            exc.close()
        except (urllib.error.URLError, TimeoutError, socket.gaierror, ValueError) as exc:
            retryable = True
            failure = exc.__class__.__name__

        if retryable and attempt < 2:
            # Same event ID and bytes on every attempt make sender retries
            # idempotent at HIVE's persistence boundary.
            delay = 0.25 * (2**attempt)
            if retry_after and retry_after.isdigit():
                delay = max(delay, min(int(retry_after), 30))
            time.sleep(delay)
            continue
        print(
            f"Operational event delivery failed after {attempt + 1} attempt(s): {failure}",
            file=sys.stderr,
        )
        return False
    return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--service", required=True)
    parser.add_argument("--source", default="github_actions")
    parser.add_argument("--event-type", required=True)
    parser.add_argument("--title", required=True)
    parser.add_argument("--summary", required=True)
    parser.add_argument("--severity", default="critical", choices=["info", "warning", "critical"])
    parser.add_argument("--event-id", default="")
    parser.add_argument("--release-id", default="")
    parser.add_argument("--url", default="")
    args = parser.parse_args()
    event_id = args.event_id or f"{args.source}:{args.service}:{os.getenv('GITHUB_RUN_ID', datetime.now(UTC).isoformat())}"
    try:
        delivered = send_event(
            {
                "event_id": event_id,
                "source": args.source,
                "service": args.service,
                "severity": args.severity,
                "event_type": args.event_type,
                "title": args.title,
                "summary": args.summary,
                "release_id": args.release_id or os.getenv("GITHUB_SHA") or None,
                "url": args.url or None,
                "details": {
                    "repository": os.getenv("GITHUB_REPOSITORY"),
                    "workflow": os.getenv("GITHUB_WORKFLOW"),
                    "runId": os.getenv("GITHUB_RUN_ID"),
                    "runAttempt": os.getenv("GITHUB_RUN_ATTEMPT"),
                },
            }
        )
    except Exception as exc:  # noqa: BLE001
        print(f"Operational event delivery failed: {exc.__class__.__name__}", file=sys.stderr)
        delivered = False
    if not delivered and os.getenv("GITHUB_ACTIONS", "").lower() == "true":
        print(
            "::error::Operational alert was not delivered after bounded retries; "
            "reconcile the run-linked event before considering it closed.",
            file=sys.stderr,
        )
    return 0 if delivered else 1


if __name__ == "__main__":
    raise SystemExit(main())
