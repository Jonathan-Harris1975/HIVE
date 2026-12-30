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


def require(value: bool) -> None:
    if not value:
        raise SelectionHeld("immutable release observation held")


def epoch(service: dict[str, Any], service_id: str) -> tuple[Any, ...]:
    deployment_id = service.get("latest_deployment_id")
    status = service.get("status")
    active = service.get("active_deployment_id")
    app_id = service.get("app_id")
    require(
        service.get("id") == service_id
        and isinstance(deployment_id, str) and bool(UUID.fullmatch(deployment_id))
        and isinstance(app_id, str) and bool(UUID.fullmatch(app_id))
        and status in ("HEALTHY", "PAUSED")
        and (active == deployment_id if status == "HEALTHY" else active in (None, "", deployment_id))
        and isinstance(service.get("version"), str) and bool(service["version"])
        and isinstance(service.get("updated_at"), str)
    )
    require(datetime.fromisoformat(service["updated_at"]).tzinfo is not None)
    paused_at = service.get("paused_at") if status == "PAUSED" else None
    if status == "PAUSED":
        require(isinstance(paused_at, str))
        require(datetime.fromisoformat(paused_at).tzinfo is not None)
    state = service.get("state") or {}
    auto = (state.get("auto_release") or {}).get("groups")
    require(auto is None or auto == [])
    desired = (state.get("desired_deployment") or {}).get("groups")
    if desired is not None:
        require(isinstance(desired, list) and len(desired) <= 1)
        require(all(isinstance(g, dict) and g.get("deployment_ids") == [deployment_id] for g in desired))
    return (service_id, app_id, status, deployment_id, active, paused_at,
            service["version"], service["updated_at"], desired, auto)


def projection(deployment: dict[str, Any], service_id: str, app_id: str,
               deployment_id: str, status: str, source_sha: str, ref: str) -> dict[str, Any]:
    require(deployment["id"] == deployment_id and deployment.get("service_id") == service_id
            and deployment.get("app_id") == app_id)
    require(deployment.get("status") in
            (("HEALTHY",) if status == "HEALTHY" else ("HEALTHY", "STOPPED", "STASHED")))
    d = deployment["definition"]
    require(d.get("type") == "WEB" and all(d.get(k) is None for k in ("git", "archive", "model", "database")))
    docker = d["docker"]
    require(docker.get("image") == ref and docker.get("privileged") is False
            and docker.get("command") == "" and docker.get("args") == [] and docker.get("entrypoint") == []
            and isinstance(docker.get("image_registry_secret"), str) and bool(docker["image_registry_secret"]))
    digest = ref.split("@", 1)[1]
    require(deployment["metadata"]["docker"].get("resolved_digest") == digest)
    provisioning = deployment.get("provisioning_info") or {}
    require(provisioning.get("sha") in (None, "", source_sha))
    reported_image = provisioning.get("image")
    if reported_image not in (None, ""):
        require(isinstance(reported_image, str))
        match = re.search(r"(?:^|@)(sha256:[a-f0-9]{64})$", reported_image)
        require(match is not None and match.group(1) == digest)
    require(d["regions"] == ["fra"])
    require(len(d["instance_types"]) == len(d["scalings"]) == 1)
    instance, scale = d["instance_types"][0], d["scalings"][0]
    require(instance.get("type") in ("eco-small", "eSmall"))
    require(type(scale.get("min")) is int and type(scale.get("max")) is int
            and scale["min"] == scale["max"] == 1)
    for obj in (instance, scale):
        require(obj.get("scopes") in (None, [], ["region:fra"]))
    require(len(d["ports"]) == 1 and d["ports"][0].get("port") == 8000
            and d["ports"][0].get("protocol") == "tcp" and d.get("routes") in (None, []))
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
    require(bool(UUID.fullmatch(service_id)) and bool(SHA.fullmatch(source_sha))
            and bool(SHA.fullmatch(expected_sha)) and bool(REF.fullmatch(ref)))
    path = f"/v1/services/{service_id}"
    first = epoch(_object(get(path), "service"), service_id)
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
        p = projection(_object(get(dep_path), "deployment"), service_id, app_id,
                       deployment_id, status, source_sha, ref)
        rows = _complete_list(get(all_path), "instances")
        require(all(row.get("service_id") == service_id and row.get("app_id") == app_id
                    and row.get("status") in STATES for row in rows))
        if status == "PAUSED":
            require(not rows)
        else:
            require(len(rows) == 1 and rows[0].get("status") == "HEALTHY")
            # Documented deployment filter proves membership, not the provider's
            # disclaimed xyz_deployment_id field.
            exact = _complete_list(get(exact_path), "instances")
            require(len(exact) == 1 and exact[0].get("id") == rows[0]["id"]
                    and exact[0].get("app_id") == app_id and exact[0].get("service_id") == service_id
                    and exact[0].get("status") == "HEALTHY")
        return p, [row["id"] for row in rows]

    a, b = read(), read()
    require(a == b and first == epoch(_object(get(path), "service"), service_id))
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
        require(os.getenv("HIVE_RUNTIME_RELEASE_MODE") == "immutable")
        token = os.environ["KOYEB_TOKEN"].strip()
        require(bool(token))
        result = observe(
            os.environ["KOYEB_SERVICE"].strip(), os.environ["HIVE_RUNTIME_IMAGE_SOURCE_SHA"].strip(),
            os.environ["HIVE_RUNTIME_IMAGE_REF"].strip(), os.environ["EXPECTED_DEPLOYMENT_SHA"].strip(),
            get=lambda path: provider_get(path, token), observed_at=datetime.now(UTC).isoformat(),
        )
        Path("immutable-runtime-observation.json").write_text(json.dumps(result, indent=2) + "\n")
        print(json.dumps(result, sort_keys=True))
        return 0
    except (SelectionHeld, OSError, ValueError, TypeError, KeyError, AttributeError):
        # Provider errors may contain private definitions or tokens.
        print('{"event":"hive.immutable-provider-observation.held","reason":"exact-provider-evidence-unverified"}')
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
