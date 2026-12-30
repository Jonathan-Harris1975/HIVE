#!/usr/bin/env python3
"""Dynamic security contract for the disposable, network-isolated HIVE API.

The target is deliberately fixed to loopback. Run within the fixture container,
never against a runtime service. The fixture has no provider credentials.
"""
from __future__ import annotations

import http.client
import json
import os
import time


HOST = "127.0.0.1"
PORT = 8080


def main() -> None:
    assert os.environ.get("HIVE_PRIVATE_SECURITY_FIXTURE") == "true", "Expected isolated fixture"
    admin = os.environ["ADMIN_BEARER_TOKEN"]
    ops = os.environ["OPS_EVENT_INGEST_TOKEN"]
    aims = os.environ["AIMS_API_KEY"]
    assert len({admin, ops, aims}) == 3 and min(map(len, (admin, ops, aims))) >= 32
    results: list[str] = []

    def request(method: str, path: str, *, token: str | None = None,
                body: bytes | None = None, headers: dict[str, str] | None = None, source_octet: int = 1
                ) -> tuple[int, dict[str, str], bytes]:
        supplied = {"Accept": "application/json", **(headers or {})}
        if body is not None:
            supplied["Content-Type"] = "application/json"
        if token is not None:
            supplied["Authorization"] = f"Bearer {token}"
        conn = http.client.HTTPConnection(HOST, PORT, timeout=8, source_address=(f"127.0.0.{source_octet}", 0))
        try:
            conn.request(method, path, body=body, headers=supplied)
            response = conn.getresponse()
            return response.status, dict((key.lower(), value) for key, value in response.getheaders()), response.read(2**20)
        finally:
            conn.close()

    def check(label: str, method: str, path: str, expected: int, **kwargs: object) -> tuple[dict[str, str], bytes]:
        # Keyword arguments are constructed only by the fixed cases below.
        status, headers, data = request(method, path, **kwargs)  # type: ignore[arg-type]
        assert status == expected, f"{label}: expected HTTP {expected}, observed {status}"
        for secret in (admin, ops, aims):
            assert secret.encode() not in data, f"{label}: response contains credential"
            assert all(secret not in value for value in headers.values()), f"{label}: header contains credential"
        results.append(label)
        return headers, data

    for _ in range(30):
        try:
            if request("GET", "/livez")[0] == 200:
                break
        except OSError:
            pass
        time.sleep(1)
    else:
        raise AssertionError("Isolated API did not become live")

    _, live = check("livez", "GET", "/livez", 200)
    assert json.loads(live)["ok"] is True
    _, ready = check("readyz", "GET", "/readyz", 200)
    ready_payload = json.loads(ready)
    assert ready_payload["ready"] is True and "checks" not in ready_payload
    headers, detail = check("authenticated readiness", "GET", "/v1/runtime/readiness", 200, token=admin)
    assert json.loads(detail)["ready"] is True
    for header, value in (
        ("x-content-type-options", "nosniff"),
        ("x-frame-options", "DENY"),
        ("referrer-policy", "no-referrer"),
        ("cache-control", "no-store"),
        ("strict-transport-security", "max-age=31536000; includeSubDomains"),
    ):
        assert headers.get(header) == value, f"Missing/incorrect security header: {header}"
    assert "frame-ancestors 'none'" in headers.get("content-security-policy", "")
    for path in ("/docs", "/redoc", "/openapi.json"):
        check("private docs " + path, "GET", path, 404)
    check("untrusted host", "GET", "/livez", 400, headers={"Host": "unauthorized.invalid"})
    for source_octet, (method, path) in enumerate((
        ("GET", "/v1/runtime/readiness"),
        ("GET", "/v1/system/runtime-stats"),
        ("GET", "/v1/system/ops-events"),
        ("GET", "/v1/files/list"),
        ("GET", "/v1/repositories"),
        ("GET", "/v1/repositories/estate/readiness"),
        ("GET", "/v1/monthly-review/jobs/2026-11"),
        ("GET", "/v1/github-approvals"),
        ("POST", "/v1/repositories/refresh-all"),
        ("POST", "/v1/monthly-review/generate"),
        ("POST", "/v1/services/RAMS/ensure-ready"),
        ("POST", "/v1/github-approvals/decision"),
        ("POST", "/v1/chat"),
    ), start=2):
        body = b"{}" if method == "POST" else None
        check(f"anonymous {method} {path}", method, path, 401, body=body, source_octet=source_octet)
        check(f"wrong credential {method} {path}", method, path, 403, token="not-the-fixture-administrator", body=body, source_octet=source_octet)
        # Successful read clears only local test lockouts, matching the actual admin contract.
        check("authenticated recovery " + path, "GET", "/v1/runtime/readiness", 200, token=admin, source_octet=source_octet)
    for index in range(10):
        check(f"rate limit guess {index+1}", "GET", "/v1/runtime/readiness", 403, token="isolated-invalid-guess", source_octet=25)
    check("rate limit lockout", "GET", "/v1/runtime/readiness", 429, token="isolated-invalid-guess", source_octet=25)
    check("valid credential recovers despite lockout", "GET", "/v1/runtime/readiness", 200, token=admin, source_octet=25)
    check("ops rejects anonymous", "POST", "/v1/ops/events", 401, body=b"{}")
    check("ops rejects admin credential", "POST", "/v1/ops/events", 401, token=admin, body=b"{}")
    check("ops dedicated credential reaches schema guard", "POST", "/v1/ops/events", 422, token=ops, body=b"[]")
    check("compression rejects anonymous", "POST", "/v1/compress", 401, body=b"{}")
    check("compression rejects admin credential", "POST", "/v1/compress", 403, token=admin, body=b"{}")
    check("compression dedicated credential reaches schema guard", "POST", "/v1/compress", 422, token=aims, body=b"{}")
    check("body size guard", "POST", "/v1/chat", 413, body=b"x" * 65537)
    headers, _ = check("CORS rejects unknown origin", "OPTIONS", "/v1/runtime/readiness", 400,
                       headers={"Origin": "https://unauthorized.invalid", "Access-Control-Request-Method": "GET"})
    assert "access-control-allow-origin" not in headers
    headers, _ = check("CORS allows fixture origin", "OPTIONS", "/v1/runtime/readiness", 200,
                       headers={"Origin": "https://fixture.invalid", "Access-Control-Request-Method": "GET"})
    assert headers.get("access-control-allow-origin") == "https://fixture.invalid"
    print(json.dumps({"fixture": "isolated-production-mode", "target": "loopback",
                      "scope": "private HTTP contract, not live-origin acceptance",
                      "case_count": len(results), "cases": results}))


if __name__ == "__main__":
    main()
