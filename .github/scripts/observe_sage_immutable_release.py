"""Read only the fixed SAGE native immutable provider observation.

No Koyeb credential, provider URL, HIVE wake/exec, mutation, or arbitrary
query. The current signed workflow identity and independent deployed image
pin are separate; this never emits a production or D1 preflight attestation.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

ORIGIN = "https://sage.jonathan-harris.online"
AUDIENCE = ORIGIN + "/hive-immutable-observation-read"
OBSERVE = ORIGIN + "/v1/receipts/hive/immutable-runtime"
SHA = re.compile(r"[a-f0-9]{40}")
REF = re.compile(r"registry\.gitlab\.com/jh-vault-infrastructure/hive-runtime@sha256:[a-f0-9]{64}")
HASH = re.compile(r"[a-f0-9]{64}")
JWT = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


class Held(RuntimeError):
    """Only fixed local diagnostics, never provider data or credentials."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate response key")
        result[key] = value
    return result


def issuer_url(raw):
    try:
        u = urllib.parse.urlsplit(raw)
        if (u.scheme != "https" or u.username or u.password or u.port not in (None, 443)
                or u.fragment or not u.hostname or not (
                    u.hostname == "actions.githubusercontent.com" or u.hostname.endswith(".actions.githubusercontent.com"))):
            raise ValueError
        pairs = urllib.parse.parse_qsl(u.query, keep_blank_values=True)
        if any(k == "audience" for k, _ in pairs):
            raise ValueError
        pairs.append(("audience", AUDIENCE))
        return urllib.parse.urlunsplit(u._replace(query=urllib.parse.urlencode(pairs)))
    except (ValueError, TypeError):
        raise Held("oidc-endpoint-unverified") from None


def read_json(endpoint, bearer, opener, *, maximum=16384, timeout=15, stage="oidc"):
    request = urllib.request.Request(endpoint, method="GET", headers={
        "Authorization": "Bearer " + bearer, "Accept": "application/json", "Cache-Control": "no-store",
    })
    try:
        with opener.open(request, timeout=timeout) as response:
            if (response.status != 200 or response.geturl() != endpoint
                    or not response.headers.get("Content-Type", "").lower().startswith("application/json")):
                raise Held(stage + "-response-unverified")
            if stage == "sage" and response.headers.get("x-sage-hive-observation") != "v1":
                raise Held("sage-contract-unverified")
            raw = response.read(maximum + 1)
            if len(raw) > maximum:
                raise Held(stage + "-response-limit")
            result = json.loads(raw, object_pairs_hook=unique_pairs)
    except urllib.error.HTTPError as exc:
        # Project only fixed status-specific SAGE diagnostics. Never print
        # upstream response data or attempt another transport.
        allowed = {
            503: ("native_provider_http_401", "native_provider_http_403"),
            409: ("main_revision_unverified", "native_gate_unverified", "observation_epoch_changed"),
        }.get(exc.code, ())
        content_type = exc.headers.get("Content-Type", "").lower() if exc.headers else ""
        if (stage == "sage" and allowed and exc.headers and exc.headers.get("x-sage-hive-observation") == "v1"
                and (content_type.startswith("application/json") if exc.code == 503
                     else exc.geturl() == endpoint and content_type.split(";", 1)[0].strip() == "application/json")):
            try:
                raw = exc.read(257)
                reason = json.loads(raw, object_pairs_hook=unique_pairs) if len(raw) <= 256 else None
                if (isinstance(reason, dict) and set(reason) == {"ok", "code"} and reason["ok"] is False
                        and reason["code"] in allowed):
                    raise Held("sage-" + reason["code"].replace("_", "-")) from None
            except (OSError, ValueError, TypeError):
                pass
        code = exc.code if exc.code in (401, 403, 404, 409, 429, 500, 502, 503, 504) else "other"
        raise Held(f"{stage}-http-{code}") from None
    except (OSError, ValueError, TypeError):
        raise Held(stage + "-transport-or-envelope-unverified") from None
    if not isinstance(result, dict):
        raise Held(stage + "-response-unverified")
    return result


def observe(environment=None, opener=None, *, now=None):
    env = os.environ if environment is None else environment
    if env.get("HIVE_RUNTIME_RELEASE_MODE") != "immutable":
        raise Held("config-mode-unverified")
    source = env.get("HIVE_RUNTIME_IMAGE_SOURCE_SHA", "")
    ref = env.get("HIVE_RUNTIME_IMAGE_REF", "")
    expected = env.get("EXPECTED_DEPLOYMENT_SHA", "")
    if not SHA.fullmatch(source) or not REF.fullmatch(ref) or not SHA.fullmatch(expected):
        raise Held("config-image-pins-unverified")
    # An old workflow_run may start after a new main release. Do not ask for
    # evidence on its behalf, or equate a source commit with a runtime image.
    if env.get("GITHUB_REF") != "refs/heads/main" or env.get("GITHUB_SHA") != expected:
        raise Held("current-main-workflow-unverified")
    bootstrap = env.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "")
    if not bootstrap:
        raise Held("oidc-token-unavailable")
    opener = opener or urllib.request.build_opener(NoRedirect())
    token_response = read_json(issuer_url(env.get("ACTIONS_ID_TOKEN_REQUEST_URL", "")), bootstrap, opener)
    jwt = token_response.get("value")
    if not isinstance(jwt, str) or len(jwt) > 8192 or not JWT.fullmatch(jwt):
        raise Held("oidc-token-unverified")
    body = read_json(OBSERVE, jwt, opener, maximum=4096, timeout=70, stage="sage")
    if set(body) != {"version", "kind", "sourceSha", "expectedSha", "manifestDigest", "serviceIdentityVerified",
                     "deploymentIdentityVerified", "providerReleaseHash", "observedAt", "state", "providerState",
                     "activeInstances", "privateIngressVerified", "sageGateVerified", "runtimeBootVerified",
                     "d1PreflightVerified"}:
        raise Held("sage-receipt-shape-unverified")
    if (type(body["version"]) is not int or body["version"] != 1
            or body["kind"] != "hive-immutable-provider-observation"
            or body["sourceSha"] != source or body["expectedSha"] != expected
            or body["manifestDigest"] != ref.split("@", 1)[1]
            or not isinstance(body["providerReleaseHash"], str) or not HASH.fullmatch(body["providerReleaseHash"])
            or any(body[key] is not True for key in ("serviceIdentityVerified", "deploymentIdentityVerified", "privateIngressVerified"))
            or any(body[key] is not False for key in ("sageGateVerified", "runtimeBootVerified", "d1PreflightVerified"))):
        raise Held("sage-exact-pins-unverified")
    count, state = body["activeInstances"], body["providerState"]
    if type(count) is not int or (state, count) not in (("HEALTHY", 1), ("PAUSED", 0)):
        raise Held("sage-native-state-unverified")
    want = "head-not-promoted" if source != expected else "provider-image-ready" if state == "HEALTHY" else "provider-image-standby"
    if body["state"] != want:
        raise Held("sage-neutral-state-unverified")
    try:
        at = datetime.fromisoformat(body["observedAt"].replace("Z", "+00:00"))
        age = ((now or datetime.now(UTC)) - at).total_seconds()
        if at.utcoffset() is None or not -5 <= age <= 90:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise Held("sage-observation-stale") from None
    return body


def main():
    try:
        result = observe()
        Path("immutable-runtime-observation.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(result, sort_keys=True))
        return 0
    except Held as error:
        print(json.dumps({"event": "hive.immutable-provider-observation.held", "reason": str(error)}))
        return 1
    except (OSError, ValueError, TypeError, KeyError):
        print('{"event":"hive.immutable-provider-observation.held","reason":"exact-sage-observation-unverified"}')
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
