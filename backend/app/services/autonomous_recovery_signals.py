"""Correlate trusted operational failure signals into durable recovery incidents.

This deliberately records incidents without authorising repairs or releases.
"""
from __future__ import annotations

import re
from typing import Any

from app.core.governed_repositories import DEFAULT_GITHUB_SOURCES, canonical_governed_repository_id
from app.services.autonomous_incident_policy import incident_fingerprint
from app.services.autonomous_recovery_coordinator import RecoveryCoordinator

_SHA = re.compile(r"^[0-9a-fA-F]{40}$")
_FAILURE_STATES = frozenset({"failure", "failed", "error", "down", "blocked", "unavailable"})
_ALLOWED_SOURCES = frozenset({"github", "koyeb", "cloudflare", "hive", "aims_runtime"})
_ALLOWED_ENVIRONMENTS = frozenset({"production"})
_SOURCE_ALIASES = {"github_actions": "github", "koyeb_deployment_watcher": "koyeb"}
# These authenticated producers send explicit failure event types without status.
# An arbitrary severity or free-text message must never infer failure.
_FAILURE_CONTRACTS = {
    "github_actions": frozenset({"ci_failed"}),
    "koyeb_deployment_watcher": frozenset({
        "deployment_failed", "deployment_sustained_degradation",
        "deployment_watch_timeout", "deployment_attestation_refused",
    }),
}


def producer_failure_status(source: str, event_type: str) -> str:
    return "failed" if event_type.lower() in _FAILURE_CONTRACTS.get(source.lower(), ()) else "open"



def correlate_failure(
    event: dict[str, Any],
    coordinator: RecoveryCoordinator,
    *,
    allowed_repositories: frozenset[str],
) -> dict[str, object]:
    """Register an exact-revision production failure, never untrusted repair intent."""
    source = str(event.get("source") or "").strip().lower()
    source = _SOURCE_ALIASES.get(source, source)
    repository = str(event.get("service") or "").strip()
    repository_id = canonical_governed_repository_id(repository)
    if repository_id is not None:
        repository = DEFAULT_GITHUB_SOURCES[repository_id]
    revision = str(event.get("release_id") or "").strip().lower()
    state = str(event.get("status") or "").strip().lower()
    environment = str(event.get("environment") or "").strip().lower()
    signal = str(event.get("event_type") or "").strip().lower()
    # MAST may report only the exact original podcast slot and failed AIMS
    # release. It cannot register arbitrary runtime repair requests.
    if source == "mast_runtime":
        details = event.get("details")
        if signal != "publishing_slot_failure" or repository_id != "AIMS" or not isinstance(details, dict):
            return {"accepted": False, "reason": "signal_not_eligible"}
        operation = str(details.get("operation_id") or "")
        match = re.fullmatch(r"(\d{4}-\d{2}-\d{2}):friday-pm", operation)
        if not match or details.get("task") != "podcast" or details.get("reason") != "PODCAST_TRANSCRIPT_QA_EXHAUSTED" or details.get("session_id") != f"TT-{match[1]}":
            return {"accepted": False, "reason": "signal_not_eligible"}
        signal = f"publishing_slot_failure:{operation}:podcast"
    if (
        (source not in _ALLOWED_SOURCES and source != "mast_runtime")
        or environment not in _ALLOWED_ENVIRONMENTS
        or repository not in allowed_repositories
        or not _SHA.fullmatch(revision)
        or state not in _FAILURE_STATES
        or not signal or len(signal) > 100
    ):
        return {"accepted": False, "reason": "signal_not_eligible"}
    incident_id = incident_fingerprint(repository, source, signal, revision)
    registered = coordinator.register(
        incident_id=incident_id,
        repository=repository,
        revision=revision,
        signal=f"{source}:{signal}",
    )
    return {"accepted": registered, "incident_id": incident_id if registered else None,
            "reason": "recorded" if registered else "storage_unavailable"}
