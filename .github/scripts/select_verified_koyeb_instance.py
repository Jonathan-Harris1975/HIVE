#!/usr/bin/env python3
"""Select one healthy exact-revision Koyeb instance using read-only evidence.

Run after the existing deployment watch. This helper performs no exec, update,
deployment, credential export or audit action. The caller passes the validated
IDs to its fixed runtime helper, which must check Koyeb's resident environment.
Provider fields follow https://api.prod.koyeb.com/public.swagger.json.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
# Pinned CLI 5.10.2 bypasses its short-ID mapper only for this stricter form.
# Actual provider instance IDs can be UUID-shaped without satisfying UUIDv4.
CLI_UUID_V4 = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
SHA = re.compile(r"[0-9a-f]{40}")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
MAX_RESPONSE = 2_000_000


class SelectionHeld(RuntimeError):
    """A locally defined refusal; external errors are never printed."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def provider_get(path: str, token: str) -> Any:
    request = urllib.request.Request("https://app.koyeb.com" + path, method="GET",
        headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
    with urllib.request.build_opener(NoRedirect).open(request, timeout=20) as response:
        raw = response.read(MAX_RESPONSE + 1)
    if len(raw) > MAX_RESPONSE:
        raise SelectionHeld("Provider response exceeds the evidence budget")
    return json.loads(raw)


def cli_service(reference: str, token: str) -> dict[str, Any]:
    result = subprocess.run(
        ["koyeb", "services", "get", reference, "--token", token,
         "--url", "https://app.koyeb.com", "--output", "json", "--full"],
        check=False, capture_output=True, text=True, timeout=45,
    )
    if result.returncode != 0 or len(result.stdout) > MAX_RESPONSE:
        raise SelectionHeld("Configured service could not be resolved by the existing CLI")
    value = json.loads(result.stdout)
    # The CLI renders either the resource or the API's GetServiceReply wrapper.
    item = value.get("service", value) if isinstance(value, dict) else None
    if not isinstance(item, dict) or not UUID.fullmatch(str(item.get("id") or "")):
        raise SelectionHeld("CLI service identity is unavailable")
    return item


def cli_instance(reference: str, token: str) -> dict[str, Any]:
    result = subprocess.run(
        ["koyeb", "instances", "get", reference, "--token", token,
         "--url", "https://app.koyeb.com", "--output", "json", "--full"],
        check=False, capture_output=True, text=True, timeout=45,
    )
    if result.returncode != 0 or len(result.stdout) > MAX_RESPONSE:
        raise SelectionHeld("Verified instance could not be resolved by the existing CLI")
    value = json.loads(result.stdout)
    # v5.10.2 GetInstanceReply.MarshalBinary renders the instance object.
    item = value.get("instance", value) if isinstance(value, dict) else None
    if not isinstance(item, dict) or not UUID.fullmatch(str(item.get("id") or "")):
        raise SelectionHeld("CLI instance identity is unavailable")
    return item


def _object(payload: Any, kind: str) -> dict[str, Any]:
    value = payload.get(kind) if isinstance(payload, dict) else None
    if not isinstance(value, dict) or not UUID.fullmatch(str(value.get("id") or "")):
        raise SelectionHeld("Provider resource identity is unavailable")
    return value


def _complete_list(payload: Any, key: str) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        raise SelectionHeld("Provider inventory is unavailable")
    rows, count, offset = payload.get(key), payload.get("count"), payload.get("offset")
    if (not isinstance(rows, list) or type(count) is not int or type(offset) is not int or offset != 0
            or count != len(rows) or not 0 <= count <= 100 or any(not isinstance(row, dict) for row in rows)):
        raise SelectionHeld("Provider inventory is incomplete or ambiguous")
    ids = [row.get("id") for row in rows]
    if any(not isinstance(value, str) or not UUID.fullmatch(value) for value in ids) or len(set(ids)) != len(ids):
        raise SelectionHeld("Provider inventory contains invalid or duplicate identities")
    return rows


def select_instance(reference: str, expected_sha: str, *,
                    get: Callable[[str], Any], resolve: Callable[[str], dict[str, Any]],
                    resolve_instance: Callable[[str], dict[str, Any]]) -> dict[str, str]:
    parts = reference.split("/")
    if (not SHA.fullmatch(expected_sha) or len(parts) not in (1, 2)
            or any(not NAME.fullmatch(part) for part in parts)):
        raise SelectionHeld("An exact source revision and valid configured service are required")
    lookup = reference
    if len(parts) == 1 and not UUID.fullmatch(reference):
        # A bare name or short ID has no implicit app authority. Prove that the
        # complete authenticated inventory contains one possible service only.
        rows = _complete_list(get("/v1/services?limit=100&offset=0"), "services")
        matches = [row for row in rows if row.get("name") == reference
                   or (re.fullmatch(r"[0-9a-f]{8}", reference) and row["id"].startswith(reference))]
        if len(matches) != 1:
            raise SelectionHeld("Configured service name or short ID is not unique")
        lookup = matches[0]["id"]
    resolved = resolve(lookup)
    service_id = resolved.get("id")
    if not isinstance(service_id, str) or not UUID.fullmatch(service_id):
        raise SelectionHeld("CLI service identity is unavailable")
    if UUID.fullmatch(lookup) and service_id != lookup:
        raise SelectionHeld("CLI resolved a different service")
    service = _object(get(f"/v1/services/{service_id}"), "service")
    if service["id"] != service_id or (resolved.get("name") and resolved["name"] != service.get("name")):
        raise SelectionHeld("Service identity changed during resolution")
    app_id = service.get("app_id")
    if not isinstance(app_id, str) or not UUID.fullmatch(app_id):
        raise SelectionHeld("Service application identity is unavailable")
    if len(parts) == 2:
        app = _object(get(f"/v1/apps/{app_id}"), "app")
        if app["id"] != app_id or app.get("name") != parts[0] or service.get("name") != parts[1]:
            raise SelectionHeld("Configured app/service does not match the provider")
    elif not UUID.fullmatch(reference) and not re.fullmatch(r"[0-9a-f]{8}", reference) and service.get("name") != reference:
        raise SelectionHeld("Configured service name changed during resolution")
    deployment_id = service.get("active_deployment_id")
    if (not isinstance(deployment_id, str) or not UUID.fullmatch(deployment_id)
            or service.get("latest_deployment_id") != deployment_id):
        raise SelectionHeld("The active deployment is absent or another rollout is visible")

    def deployment_readback() -> None:
        deployment = _object(get(f"/v1/deployments/{deployment_id}"), "deployment")
        definition = deployment.get("definition")
        git = definition.get("git") if isinstance(definition, dict) else None
        if (deployment["id"] != deployment_id or deployment.get("service_id") != service_id
                or deployment.get("app_id") != app_id or deployment.get("status") != "HEALTHY"
                or not isinstance(git, dict) or git.get("sha") != expected_sha):
            raise SelectionHeld("Active deployment is not healthy on the exact source revision")

    deployment_readback()
    query = urllib.parse.urlencode({"service_id": service_id, "deployment_id": deployment_id,
                                   "statuses": "HEALTHY", "limit": 100, "offset": 0})
    rows = _complete_list(get(f"/v1/instances?{query}"), "instances")
    if len(rows) != 1:
        raise SelectionHeld("Exact deployment must have one unambiguous healthy instance")
    selected = rows[0]
    regional_id = selected.get("regional_deployment_id")
    if (selected.get("service_id") != service_id or selected.get("app_id") != app_id
            or selected.get("status") != "HEALTHY" or not isinstance(regional_id, str) or not UUID.fullmatch(regional_id)):
        raise SelectionHeld("Instance does not match the verified service deployment")
    instance_id = selected["id"]
    instance = _object(get(f"/v1/instances/{instance_id}"), "instance")
    for field in ("id", "service_id", "app_id", "regional_deployment_id", "status"):
        if instance.get(field) != selected.get(field):
            raise SelectionHeld("Instance changed during verification")
    # Official CLI 5.10.2's InstanceMapper recognises full UUIDv4 IDs, otherwise
    # only the unique dashless short ID. A documented 8-character candidate is
    # never trusted by construction: a read-only CLI GET must resolve it to the
    # exact full provider identity and current health already verified above.
    # If a collision requires a longer short ID, refuse rather than guess.
    cli_reference = instance_id if CLI_UUID_V4.fullmatch(instance_id) else instance_id.replace("-", "")[:8]
    cli_readback = resolve_instance(cli_reference)
    if not isinstance(cli_readback, dict) or any(cli_readback.get(field) != instance.get(field)
            for field in ("id", "service_id", "app_id", "regional_deployment_id", "status")):
        raise SelectionHeld("CLI instance reference does not match the verified provider identity")
    # Do not use Instance.xyz_deployment_id: the provider explicitly disclaims
    # that field. The authenticated deployment_id filter establishes membership.
    # Recheck that the exact active release and selected member still exist.
    deployment_readback()
    current = _object(get(f"/v1/services/{service_id}"), "service")
    if any(current.get(key) != service.get(key) for key in ("id", "app_id", "name", "active_deployment_id", "latest_deployment_id")):
        raise SelectionHeld("Service rollout changed during instance selection")
    return {"sha": expected_sha, "service_id": service_id, "deployment_id": deployment_id,
            "instance_id": instance_id, "instance_cli_ref": cli_reference, "regional_deployment_id": regional_id}


def main() -> int:
    token = os.environ.get("KOYEB_TOKEN", "").strip()
    reference = os.environ.get("KOYEB_SERVICE", "").strip()
    expected_sha = os.environ.get("EXPECTED_DEPLOYMENT_SHA", "").strip()
    try:
        if not token:
            raise SelectionHeld("Existing provider authentication is required")
        selected = select_instance(reference, expected_sha,
            get=lambda path: provider_get(path, token), resolve=lambda value: cli_service(value, token),
            resolve_instance=lambda value: cli_instance(value, token))
        if output := os.environ.get("GITHUB_OUTPUT"):
            with Path(output).open("a", encoding="utf-8") as handle:
                handle.writelines(f"{key}={value}\n" for key, value in selected.items())
        print(json.dumps({"event": "koyeb.verified_instance.selected", **selected}, sort_keys=True))
        return 0
    except (SelectionHeld, OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
        # CLI/provider errors may include private payloads, headers or tokens.
        # An unsuccessful selection never exports a partially verified identity.
        print('{"event":"koyeb.verified_instance.held","reason":"exact-runtime-instance-could-not-be-verified"}')
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
