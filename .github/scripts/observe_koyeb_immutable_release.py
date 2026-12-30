#!/usr/bin/env python3
"""Read-only provider corroboration for the owner-pinned private HIVE image.

This does not prove SAGE's live admission gate, runtime boot or D1 readiness.
Never emits the legacy production-deployment-green attestation.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.parse
import urllib.error
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from select_verified_koyeb_instance import (
    SHA, UUID, SelectionHeld, _complete_list, _object, provider_get,
)

REF = re.compile(
    r"registry\.gitlab\.com/jh-vault-infrastructure/hive-runtime@sha256:[a-f0-9]{64}"
)
STATES = ("ALLOCATING", "STARTING", "HEALTHY", "UNHEALTHY", "STOPPING", "SLEEPING")


class ObservationHeld(SelectionHeld):
    """Only constant local diagnostic reasons, never upstream error strings."""


def require(value: bool, reason: str) -> None:
    if not value:
        raise ObservationHeld(reason)


def read_provider(get: Callable[[str], Any], path: str, stage: str) -> Any:
    try:
        return get(path)
    except urllib.error.HTTPError as exc:
        code = exc.code if exc.code in (401, 403, 404, 408, 409, 422, 429, 500, 502, 503, 504) else "other"
        raise ObservationHeld(f"{stage}-http-{code}") from None
    except (SelectionHeld, OSError, ValueError, TypeError, KeyError, AttributeError):
        raise ObservationHeld(f"{stage}-transport-or-envelope") from None


def provider_object(payload: Any, kind: str) -> dict[str, Any]:
    try:
        return _object(payload, kind)
    except (SelectionHeld, TypeError, ValueError):
        raise ObservationHeld(f"{kind}-object-invalid") from None


def inventory(payload: Any, stage: str) -> list[dict[str, Any]]:
    try:
        return _complete_list(payload, "instances")
    except SelectionHeld:
        raise ObservationHeld(f"{stage}-inventory-invalid") from None


def zoned(value: Any) -> bool:
    try:
        return isinstance(value, str) and datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def epoch(service: dict[str, Any], service_id: str) -> tuple[Any, ...]:
    deployment_id = service.get("latest_deployment_id")
    status = service.get("status")
    active = service.get("active_deployment_id")
    app_id = service.get("app_id")
    require(service.get("id") == service_id, "service-identity-mismatch")
    require(isinstance(deployment_id, str) and bool(UUID.fullmatch(deployment_id)), "service-deployment-pin-invalid")
    require(isinstance(app_id, str) and bool(UUID.fullmatch(app_id)), "service-app-identity-invalid")
    require(status in ("HEALTHY", "PAUSED"), "service-state-not-stable")
    require(active == deployment_id if status == "HEALTHY" else active in (None, "", deployment_id), "service-active-deployment-mismatch")
    require(isinstance(service.get("version"), str) and bool(service["version"]), "service-version-invalid")
    require(zoned(service.get("updated_at")), "service-updated-at-invalid")
    paused_at = service.get("paused_at") if status == "PAUSED" else None
    if status == "PAUSED":
        require(zoned(paused_at), "service-pause-epoch-invalid")
    state = service.get("state") or {}
    require(isinstance(state, dict), "service-state-envelope-invalid")
    auto_state, desired_state = state.get("auto_release") or {}, state.get("desired_deployment") or {}
    require(isinstance(auto_state, dict) and isinstance(desired_state, dict), "service-rollout-envelope-invalid")
    auto = auto_state.get("groups")
    require(auto is None or auto == [], "service-auto-release-unverified")
    desired = desired_state.get("groups")
    if desired is not None:
        require(isinstance(desired, list) and len(desired) <= 1, "service-desired-group-count-invalid")
        # Koyeb clears the desired deployment list on a deliberately paused
        # service. SAGE's fixed release proof allows the empty group. Permit
        # exactly that observed shape only with the PAUSED epoch above and the
        # zero nonterminal service-wide instances checked below.
        allowed_ids = ([deployment_id], []) if status == "PAUSED" else ([deployment_id],)
        require(all(isinstance(g, dict) and g.get("deployment_ids") in allowed_ids for g in desired),
                "service-desired-deployment-mismatch")
    return (service_id, app_id, status, deployment_id, active, paused_at,
            service["version"], service["updated_at"], desired, auto)


def projection(deployment: dict[str, Any], service_id: str, app_id: str,
               deployment_id: str, status: str, source_sha: str, ref: str) -> dict[str, Any]:
    require(deployment.get("id") == deployment_id and deployment.get("service_id") == service_id,
            "deployment-identity-mismatch")
    require(deployment.get("app_id") == app_id, "deployment-app-identity-mismatch")
    require(deployment.get("status") in
            (("HEALTHY",) if status == "HEALTHY" else ("HEALTHY", "STOPPED", "STASHED")),
            "deployment-state-unverified")
    d = deployment.get("definition")
    require(isinstance(d, dict) and d.get("type") == "WEB", "deployment-definition-invalid")
    require(all(d.get(k) is None for k in ("git", "archive", "model", "database")), "deployment-source-conflict")
    docker = d.get("docker")
    require(isinstance(docker, dict) and docker.get("image") == ref, "deployment-docker-ref-mismatch")
    require(docker.get("privileged") is False and docker.get("command") == ""
            and docker.get("args") == [] and docker.get("entrypoint") == [],
            "deployment-docker-settings-unverified")
    require(isinstance(docker.get("image_registry_secret"), str) and bool(docker["image_registry_secret"]),
            "deployment-registry-binding-unverified")
    digest = ref.split("@", 1)[1]
    metadata = deployment.get("metadata")
    meta_docker = metadata.get("docker") if isinstance(metadata, dict) else None
    require(isinstance(meta_docker, dict) and meta_docker.get("resolved_digest") == digest,
            "deployment-resolved-digest-unverified")
    provisioning = deployment.get("provisioning_info") or {}
    require(isinstance(provisioning, dict) and provisioning.get("sha") in (None, "", source_sha),
            "deployment-provisioning-sha-unverified")
    reported_image = provisioning.get("image")
    if reported_image not in (None, ""):
        require(isinstance(reported_image, str), "deployment-provisioning-image-invalid")
        match = re.search(r"(?:^|@)(sha256:[a-f0-9]{64})$", reported_image)
        require(match is not None and match.group(1) == digest, "deployment-provisioning-digest-unverified")
    require(d.get("regions") == ["fra"], "deployment-region-unverified")
    instances, scales = d.get("instance_types"), d.get("scalings")
    require(isinstance(instances, list) and isinstance(scales, list)
            and len(instances) == len(scales) == 1, "deployment-compute-count-unverified")
    instance, scale = instances[0], scales[0]
    require(isinstance(instance, dict) and instance.get("type") in ("eco-small", "eSmall"),
            "deployment-compute-type-unverified")
    require(isinstance(scale, dict) and type(scale.get("min")) is int and type(scale.get("max")) is int
            and scale["min"] == scale["max"] == 1, "deployment-scaling-unverified")
    for obj in (instance, scale):
        require(obj.get("scopes") in (None, [], ["region:fra"]), "deployment-compute-scope-unverified")
    ports = d.get("ports")
    require(isinstance(ports, list) and len(ports) == 1 and isinstance(ports[0], dict)
            and ports[0].get("port") == 8000 and ports[0].get("protocol") == "tcp", "deployment-private-port-unverified")
    require(d.get("routes") in (None, []), "deployment-private-routes-unverified")
    # This is the same fixed non-secret projection order as SAGE. Never hash raw
    # provider definition, env values, tokens, registry secret names or build logs.
    return {
        "version": 1, "serviceId": service_id, "deploymentId": deployment_id,
        "source": {"repository": "github.com/jonathan-harris1975/hive", "sha": source_sha,
                   "artifactDigest": digest, "dockerRef": ref},
        "definition": {
            "type": "WEB", "regions": ["fra"], "instanceType": instance["type"],
            "instanceScopes": sorted(instance.get("scopes") or []),
            "scaling": {"min": 1, "max": 1, "scopes": sorted(scale.get("scopes") or [])},
            "ports": [[8000, "tcp"]], "routes": [],
        },
    }


def observe(service_id: str, source_sha: str, ref: str, expected_sha: str, *,
            get: Callable[[str], Any], observed_at: str) -> dict[str, Any]:
    require(bool(UUID.fullmatch(service_id)), "config-service-identity-invalid")
    require(bool(SHA.fullmatch(source_sha)), "config-source-sha-invalid")
    require(bool(SHA.fullmatch(expected_sha)), "config-expected-sha-invalid")
    require(bool(REF.fullmatch(ref)), "config-docker-ref-invalid")
    path = f"/v1/services/{service_id}"
    first = epoch(provider_object(read_provider(get, path, "service-read"), "service"), service_id)
    _, app_id, status, deployment_id, *_ = first
    dep_path = f"/v1/deployments/{deployment_id}"
    q = urllib.parse.urlencode([
        ("service_id", service_id), ("limit", "100"), ("offset", "0"),
        *[("statuses", state) for state in STATES],
    ])
    # Read the service-wide nonterminal inventory, so a second deployment or
    # stopping/starting instance cannot hide behind a HEALTHY-only filter.
    all_path = f"/v1/instances?{q}"
    exact_path = "/v1/instances?" + urllib.parse.urlencode({
        "service_id": service_id, "deployment_id": deployment_id,
        "statuses": "HEALTHY", "limit": 100, "offset": 0,
    })

    def read() -> tuple[dict[str, Any], list[str]]:
        p = projection(provider_object(read_provider(get, dep_path, "deployment-read"), "deployment"), service_id, app_id,
                       deployment_id, status, source_sha, ref)
        rows = inventory(read_provider(get, all_path, "service-instances-read"), "service")
        require(all(row.get("service_id") == service_id and row.get("app_id") == app_id
                    and row.get("status") in STATES for row in rows), "service-instance-identity-or-state-unverified")
        if status == "PAUSED":
            require(not rows, "paused-service-has-active-instances")
        else:
            require(len(rows) == 1 and rows[0].get("status") == "HEALTHY", "healthy-service-instance-count-unverified")
            # Documented deployment filter proves membership, not the provider's
            # disclaimed xyz_deployment_id field.
            exact = inventory(read_provider(get, exact_path, "deployment-instances-read"), "deployment")
            require(len(exact) == 1 and exact[0].get("id") == rows[0]["id"]
                    and exact[0].get("app_id") == app_id and exact[0].get("service_id") == service_id
                    and exact[0].get("status") == "HEALTHY", "deployment-instance-membership-unverified")
        return p, [row["id"] for row in rows]

    a, b = read(), read()
    require(a == b, "deployment-or-instance-epoch-changed")
    require(first == epoch(provider_object(read_provider(get, path, "service-reread"), "service"), service_id),
            "service-epoch-changed")
    provider_hash = hashlib.sha256(
        json.dumps(a[0], separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    deployed = expected_sha == source_sha
    return {
        "version": 1, "kind": "hive-immutable-provider-observation",
        "sourceSha": source_sha, "expectedSha": expected_sha,
        "manifestDigest": ref.split("@", 1)[1],
        "serviceIdentityVerified": True, "deploymentIdentityVerified": True,
        "providerReleaseHash": provider_hash, "observedAt": observed_at,
        "state": ("head-not-promoted" if not deployed else
                  "provider-image-ready" if status == "HEALTHY" else "provider-image-standby"),
        "providerState": status, "activeInstances": len(a[1]),
        "privateIngressVerified": True, "sageGateVerified": False,
        "runtimeBootVerified": False, "d1PreflightVerified": False,
    }


def main() -> int:
    try:
        require(os.getenv("HIVE_RUNTIME_RELEASE_MODE") == "immutable", "config-mode-invalid")
        token = os.getenv("KOYEB_TOKEN", "").strip()
        require(bool(token), "config-provider-token-missing")
        result = observe(
            os.getenv("KOYEB_SERVICE", "").strip(), os.getenv("HIVE_RUNTIME_IMAGE_SOURCE_SHA", "").strip(),
            os.getenv("HIVE_RUNTIME_IMAGE_REF", "").strip(), os.getenv("EXPECTED_DEPLOYMENT_SHA", "").strip(),
            get=lambda path: provider_get(path, token), observed_at=datetime.now(UTC).isoformat(),
        )
        Path("immutable-runtime-observation.json").write_text(json.dumps(result, indent=2) + "\n")
        print(json.dumps(result, sort_keys=True))
        return 0
    except ObservationHeld as exc:
        # All ObservationHeld reasons are generated locally from constant labels
        # and the bounded HTTP-status allowlist; never forward provider messages.
        print(json.dumps({"event": "hive.immutable-provider-observation.held", "reason": str(exc)}))
        return 1
    except (SelectionHeld, OSError, ValueError, TypeError, KeyError, AttributeError):
        print('{"event":"hive.immutable-provider-observation.held","reason":"exact-provider-evidence-unverified"}')
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
