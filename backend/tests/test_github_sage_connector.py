from __future__ import annotations

import json
import unittest

import httpx

from app.core.config import Settings
from app.services.connectors import github_connector

_TOKEN = "x" * 64
_PROVIDER_SECRET = "legacy-provider-secret"
_REPO = "Jonathan-Harris1975/HIVE"
_PATH = "https://sage.jonathan-harris.online/v1/egress/hive/github/connector-status"


def _settings(**overrides: object) -> Settings:
    return Settings(
        _env_file=None,
        **{
            "github_token": _PROVIDER_SECRET,
            "github_repository": _REPO,
            "hive_github_egress_enabled": True,
            "hive_github_egress_caller_token": _TOKEN,
            **overrides,
        },
    )


def _receipt() -> dict[str, object]:
    return {
        "ok": True,
        "service": "HIVE",
        "scope": "github_connector_status",
        "rate_limit": {"limit": 5000, "remaining": 4999, "reset": 123},
        "repository": {"full_name": _REPO, "default_branch": "main", "private": False},
    }


class GithubSageConnectorTests(unittest.IsolatedAsyncioTestCase):
    async def test_selected_mode_one_fixed_request_no_provider_secret(self):
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.headers["authorization"], "Bearer " + _TOKEN)
            self.assertNotIn(_PROVIDER_SECRET, str(request.headers))
            self.assertEqual(request.content, b"")
            return httpx.Response(200, json=_receipt())

        report = await github_connector.report(_settings(), transport=httpx.MockTransport(handler))
        self.assertEqual(calls, [_PATH])
        self.assertTrue(report.healthy)
        self.assertTrue(report.authenticated)
        self.assertEqual(report.rate_limit, {"limit": 5000, "remaining": 4999, "reset": 123})
        self.assertEqual(report.diagnostics["transport"], "sage")
        self.assertEqual(report.diagnostics["full_name"], _REPO)

    async def test_sage_without_local_provider_secret_reports_healthy(self):
        report = await github_connector.report(
            _settings(github_token=""), transport=httpx.MockTransport(lambda _: httpx.Response(200, json=_receipt()))
        )
        self.assertTrue(report.healthy)

    async def test_token_and_repo_misconfiguration_have_no_network_fallback(self):
        def deny(_: httpx.Request) -> httpx.Response:
            self.fail("unexpected request")

        for override in (
            {"hive_github_egress_caller_token": ""},
            {"hive_github_egress_caller_token": "invalid"},
            {"github_repository": "foreign-owner/example"},
            {"github_repository": "Jonathan-Harris1975/.."},
            {"github_repository": "Jonathan-Harris1975/HIVE?x"},
        ):
            with self.subTest(override=override):
                report = await github_connector.report(_settings(**override), transport=httpx.MockTransport(deny))
                self.assertFalse(report.healthy)
                self.assertFalse(report.configured)
                self.assertEqual(report.diagnostics, {"transport": "sage"})

    async def test_gateway_errors_redirects_and_bad_receipts_never_fall_back(self):
        responses = [
            httpx.Response(401),
            httpx.Response(503),
            httpx.Response(302, headers={"location": "https://api.github.com/rate_limit"}),
            httpx.Response(200, text="upstream raw data"),
            httpx.Response(200, json={**_receipt(), "scope": "wrong"}),
            httpx.Response(200, json={**_receipt(), "raw": "untrusted"}),
            httpx.Response(200, json={**_receipt(), "rate_limit": {"limit": True, "remaining": 1, "reset": 2}}),
            httpx.Response(200, json={**_receipt(), "rate_limit": {"limit": 1, "remaining": 2, "reset": 2}}),
            httpx.Response(200, json={**_receipt(), "repository": {**_receipt()["repository"], "full_name": "other"}}),
            httpx.Response(200, json={**_receipt(), "repository": None}),
            httpx.Response(200, content=b"x" * 4097, headers={"content-type": "application/json"}),
            httpx.Response(
                200,
                content=json.dumps(_receipt()).replace('"ok": true', '"ok": false, "ok": true'),
                headers={"content-type": "application/json"},
            ),
        ]
        for response in responses:
            calls: list[str] = []

            def handler(request: httpx.Request) -> httpx.Response:
                calls.append(str(request.url))
                return response

            report = await github_connector.report(_settings(), transport=httpx.MockTransport(handler))
            self.assertEqual(calls, [_PATH])
            self.assertFalse(report.healthy)
            self.assertFalse(report.authenticated)
            self.assertEqual(report.diagnostics, {"transport": "sage"})
            self.assertNotIn(_PROVIDER_SECRET, report.error or "")

    async def test_transport_failure_never_falls_back(self):
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            raise httpx.ReadTimeout("redacted provider failure", request=request)

        report = await github_connector.report(_settings(), transport=httpx.MockTransport(handler))
        self.assertEqual(calls, [_PATH])
        self.assertEqual(report.error, "sage_github_connector_unavailable")

    async def test_no_expected_repo_requires_exact_null(self):
        def handler(_: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={**_receipt(), "repository": None})

        report = await github_connector.report(
            _settings(github_repository=""), transport=httpx.MockTransport(handler)
        )
        self.assertTrue(report.healthy)
        self.assertEqual(report.diagnostics, {"transport": "sage"})

        mismatch = await github_connector.report(
            _settings(github_repository=""),
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=_receipt())),
        )
        self.assertFalse(mismatch.healthy)

    async def test_legacy_path_stays_unchanged_while_explicitly_off(self):
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            self.assertEqual(request.headers["authorization"], "Bearer " + _PROVIDER_SECRET)
            if request.url.path == "/rate_limit":
                return httpx.Response(200, json={"resources": {"core": _receipt()["rate_limit"]}})
            return httpx.Response(200, json=_receipt()["repository"])

        report = await github_connector.report(
            _settings(hive_github_egress_enabled=False), transport=httpx.MockTransport(handler)
        )
        self.assertTrue(report.healthy)
        self.assertEqual(calls, ["https://api.github.com/rate_limit", "https://api.github.com/repos/" + _REPO])
