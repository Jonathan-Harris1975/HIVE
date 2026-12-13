"""Authenticated instance selection must fail closed before any runtime exec."""
import copy
import io
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.parse
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import select_verified_koyeb_instance as selector

SERVICE = "11111111-1111-1111-1111-111111111111"
APP = "22222222-2222-2222-2222-222222222222"
DEPLOYMENT = "33333333-3333-3333-3333-333333333333"
INSTANCE = "44444444-4444-4444-8444-444444444444"
ACTUAL_NON_V4_INSTANCE = "455bbdae-9022-9f7a-a4ae-c52a67f8c46a"
REGIONAL = "55555555-5555-5555-5555-555555555555"
OTHER = "99999999-9999-9999-9999-999999999999"
SHA = "a" * 40


class Provider:
    def __init__(self):
        self.service = {"id": SERVICE, "name": "rams", "app_id": APP,
                        "active_deployment_id": DEPLOYMENT, "latest_deployment_id": DEPLOYMENT}
        self.deployment = {"id": DEPLOYMENT, "service_id": SERVICE, "app_id": APP,
                           "status": "HEALTHY", "definition": {"git": {"sha": SHA}}}
        self.instance = {"id": INSTANCE, "service_id": SERVICE, "app_id": APP,
                         "regional_deployment_id": REGIONAL, "status": "HEALTHY"}
        self.services = {"services": [self.service], "count": 1, "offset": 0}
        self.instances = {"instances": [self.instance], "count": 1, "offset": 0}
        self.calls = []
        self.on_instance = None

    def get(self, path):
        self.calls.append(path)
        if path.startswith("/v1/services?"):
            return copy.deepcopy(self.services)
        if path == f"/v1/services/{SERVICE}":
            return {"service": copy.deepcopy(self.service)}
        if path == f"/v1/apps/{APP}":
            return {"app": {"id": APP, "name": "production"}}
        if path == f"/v1/deployments/{DEPLOYMENT}":
            return {"deployment": copy.deepcopy(self.deployment)}
        if path.startswith("/v1/instances?"):
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
            assert query == {"service_id": [SERVICE], "deployment_id": [DEPLOYMENT],
                             "statuses": ["HEALTHY"], "limit": ["100"], "offset": ["0"]}
            return copy.deepcopy(self.instances)
        if path == f"/v1/instances/{self.instance['id']}":
            if self.on_instance:
                self.on_instance()
            return {"instance": copy.deepcopy(self.instance)}
        raise AssertionError("Unexpected provider path: " + path)


class SelectInstanceTests(unittest.TestCase):
    def setUp(self):
        self.provider = Provider()
        self.resolve = Mock(return_value={"id": SERVICE, "name": "rams"})
        self.resolve_instance = Mock(side_effect=lambda _reference: copy.deepcopy(self.provider.instance))

    def select(self, reference=SERVICE, sha=SHA):
        return selector.select_instance(reference, sha, get=self.provider.get, resolve=self.resolve,
                                        resolve_instance=self.resolve_instance)

    def test_full_uuid_app_name_bare_unique_name_and_unique_short_id(self):
        for reference, resolved in [(SERVICE, SERVICE), ("production/rams", "production/rams"), ("rams", SERVICE), ("11111111", SERVICE)]:
            with self.subTest(reference=reference):
                self.assertEqual(self.select(reference), {"sha": SHA, "service_id": SERVICE, "deployment_id": DEPLOYMENT,
                    "instance_id": INSTANCE, "instance_cli_ref": INSTANCE, "regional_deployment_id": REGIONAL})
                self.resolve.assert_called_with(resolved)
                self.resolve_instance.assert_called_with(INSTANCE)
        self.assertTrue(all(path.startswith("/v1/") for path in self.provider.calls))

    def test_app_mismatch_and_ambiguous_bare_name_hold(self):
        with self.assertRaises(selector.SelectionHeld):
            self.select("other/rams")
        self.provider.services = {"services": [self.provider.service, {**self.provider.service, "id": OTHER}], "count": 2, "offset": 0}
        with self.assertRaises(selector.SelectionHeld):
            self.select("rams")

    def test_partial_missing_duplicate_and_malformed_inventory_hold(self):
        for inventory in [{"instances": [], "count": 1, "offset": 0}, {"instances": [self.provider.instance], "offset": 0},
                          {"instances": [self.provider.instance], "count": 1, "offset": 100},
                          {"instances": [self.provider.instance] * 2, "count": 2, "offset": 0},
                          {"instances": [self.provider.instance], "count": True, "offset": 0}]:
            with self.subTest(inventory=inventory):
                self.provider.instances = inventory
                with self.assertRaises(selector.SelectionHeld):
                    self.select()

    def test_multiple_healthy_instances_cannot_be_chosen_arbitrarily(self):
        self.provider.instances = {"instances": [self.provider.instance, {**self.provider.instance, "id": OTHER}], "count": 2, "offset": 0}
        with self.assertRaises(selector.SelectionHeld):
            self.select()

    def test_wrong_source_sha_or_unhealthy_active_deployment_hold(self):
        for patch_value in [{"status": "DEPLOYING"}, {"service_id": OTHER}, {"app_id": OTHER},
                            {"definition": {"git": {"sha": "b" * 40}}}, {"definition": {"git": {}}}]:
            with self.subTest(patch_value=patch_value):
                self.provider = Provider()
                self.provider.deployment.update(patch_value)
                with self.assertRaises(selector.SelectionHeld):
                    self.select()

    def test_wrong_instance_service_region_or_health_hold(self):
        for patch_value in [{"status": "STOPPED"}, {"service_id": OTHER}, {"app_id": OTHER}, {"regional_deployment_id": ""}]:
            with self.subTest(patch_value=patch_value):
                self.provider = Provider()
                self.provider.instance.update(patch_value)
                with self.assertRaises(selector.SelectionHeld):
                    self.select()

    def test_new_rollout_and_rollout_during_selection_hold(self):
        self.provider.service["latest_deployment_id"] = OTHER
        with self.assertRaises(selector.SelectionHeld):
            self.select()
        self.provider = Provider()
        self.provider.on_instance = lambda: self.provider.service.update(latest_deployment_id=OTHER)
        with self.assertRaises(selector.SelectionHeld):
            self.select()

    def test_instance_readback_and_deployment_readback_cannot_drift(self):
        for mutation in [lambda: self.provider.instance.update(regional_deployment_id=OTHER),
                         lambda: self.provider.deployment.update(status="UNHEALTHY")]:
            self.provider = Provider()
            self.provider.on_instance = mutation
            with self.assertRaises(selector.SelectionHeld):
                self.select()

    def test_invalid_references_and_incomplete_sha_never_contact_provider(self):
        for reference, sha in [("--token", SHA), ("app/name/extra", SHA), ("https://other.example/", SHA),
                               (SERVICE, "short"), (SERVICE, "A" * 40)]:
            with self.subTest(reference=reference), self.assertRaises(selector.SelectionHeld):
                self.select(reference, sha)
        self.assertEqual(self.provider.calls, [])
        self.resolve.assert_not_called()
        self.resolve_instance.assert_not_called()

    def test_actual_non_v4_provider_id_uses_readback_verified_short_cli_reference(self):
        self.provider.instance['id'] = ACTUAL_NON_V4_INSTANCE
        self.assertFalse(selector.CLI_UUID_V4.fullmatch(ACTUAL_NON_V4_INSTANCE))
        result = self.select()
        self.resolve_instance.assert_called_once_with('455bbdae')
        self.assertEqual(result['instance_cli_ref'], '455bbdae')
        self.assertEqual(result['instance_id'], ACTUAL_NON_V4_INSTANCE)
        self.assertIn('/v1/instances/' + ACTUAL_NON_V4_INSTANCE, self.provider.calls)

    def test_cli_short_reference_cannot_substitute_a_different_instance_or_binding(self):
        self.provider.instance['id'] = ACTUAL_NON_V4_INSTANCE
        for mutation in [{'id': OTHER}, {'service_id': OTHER}, {'app_id': OTHER},
                         {'regional_deployment_id': OTHER}, {'status': 'STOPPED'}]:
            with self.subTest(mutation=mutation):
                self.resolve_instance.side_effect = None
                self.resolve_instance.return_value = {**self.provider.instance, **mutation}
                with self.assertRaises(selector.SelectionHeld):
                    self.select()

    def test_ambiguous_or_unavailable_short_cli_reference_holds_without_fallback(self):
        self.provider.instance['id'] = ACTUAL_NON_V4_INSTANCE
        self.resolve_instance.side_effect = selector.SelectionHeld('CLI cannot resolve short ID')
        with self.assertRaises(selector.SelectionHeld):
            self.select()
        self.resolve_instance.assert_called_once_with('455bbdae')

    def test_rollout_during_cli_readback_is_still_rechecked(self):
        def readback(_reference):
            self.provider.service['latest_deployment_id'] = OTHER
            return copy.deepcopy(self.provider.instance)
        self.resolve_instance.side_effect = readback
        with self.assertRaises(selector.SelectionHeld):
            self.select()

    def test_provider_get_never_follows_a_credential_redirect(self):
        opener = Mock()
        opener.open.side_effect = urllib.error.HTTPError("https://app.koyeb.com/fixture", 302,
            "Found", {"Location": "https://unrelated.example/private"}, None)
        with patch.object(selector.urllib.request, "build_opener", return_value=opener) as build:
            with self.assertRaises(urllib.error.HTTPError):
                selector.provider_get("/v1/services/fixture", "fixture-token")
            build.assert_called_once_with(selector.NoRedirect)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.full_url, "https://app.koyeb.com/v1/services/fixture")

    def test_cli_capture_pins_api_origin_and_does_not_print_provider_payload(self):
        with patch.object(selector.subprocess, "run", return_value=SimpleNamespace(returncode=0,
                stdout=json.dumps({"service": self.provider.service}), stderr="private-error")) as run:
            self.assertEqual(selector.cli_service(SERVICE, "fixture-token")["id"], SERVICE)
            command = run.call_args.args[0]
            self.assertEqual(command[:4], ["koyeb", "services", "get", SERVICE])
            self.assertIn("--full", command)
            self.assertEqual(command[command.index("--url") + 1], "https://app.koyeb.com")
            self.assertTrue(run.call_args.kwargs["capture_output"])

    def test_cli_instance_read_is_fixed_get_captured_and_full_identity_only(self):
        self.provider.instance['id'] = ACTUAL_NON_V4_INSTANCE
        for payload in [self.provider.instance, {'instance': self.provider.instance}]:
            with self.subTest(payload=payload), patch.object(selector.subprocess, 'run', return_value=SimpleNamespace(
                    returncode=0, stdout=json.dumps(payload), stderr='private-error')) as run:
                self.assertEqual(selector.cli_instance('455bbdae', 'fixture-token'), self.provider.instance)
                command = run.call_args.args[0]
                self.assertEqual(command[:4], ['koyeb', 'instances', 'get', '455bbdae'])
                self.assertEqual(command[command.index('--url') + 1], 'https://app.koyeb.com')
                self.assertIn('--full', command)
                self.assertTrue(run.call_args.kwargs['capture_output'])

    def test_cli_instance_failure_cannot_export_partial_selection_or_error_text(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'output'
            with patch.dict(os.environ, {'KOYEB_SERVICE': SERVICE, 'KOYEB_TOKEN': 'fixture-token',
                    'EXPECTED_DEPLOYMENT_SHA': SHA, 'GITHUB_OUTPUT': str(output)}), patch.object(
                    selector, 'provider_get', side_effect=lambda path, _token: self.provider.get(path)), patch.object(
                    selector, 'cli_service', side_effect=lambda reference, _token: self.resolve(reference)), patch.object(
                    selector, 'cli_instance', side_effect=ValueError('private Bearer fixture-token upstream')), redirect_stdout(io.StringIO()) as printed:
                self.assertEqual(selector.main(), 1)
            self.assertFalse(output.exists())
            self.assertNotIn('fixture-token', printed.getvalue())
            self.assertNotIn(INSTANCE, printed.getvalue())

    def test_only_successful_complete_selection_exports_validated_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            environment = {"KOYEB_SERVICE": SERVICE, "KOYEB_TOKEN": "fixture-token",
                           "EXPECTED_DEPLOYMENT_SHA": SHA, "GITHUB_OUTPUT": str(output)}
            with patch.dict(os.environ, environment), patch.object(selector, "provider_get", side_effect=lambda path, _token: self.provider.get(path)), \
                    patch.object(selector, "cli_service", side_effect=lambda reference, _token: self.resolve(reference)), \
                    patch.object(selector, "cli_instance", side_effect=lambda reference, _token: self.resolve_instance(reference)), redirect_stdout(io.StringIO()) as printed:
                self.assertEqual(selector.main(), 0)
            self.assertEqual(len(output.read_text().splitlines()), 6)
            self.assertNotIn("fixture-token", printed.getvalue())
            self.assertNotIn("fixture-token", output.read_text())

    def test_external_error_never_prints_secrets_or_partial_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            with patch.dict(os.environ, {"KOYEB_SERVICE": SERVICE, "KOYEB_TOKEN": "fixture-token",
                    "EXPECTED_DEPLOYMENT_SHA": SHA, "GITHUB_OUTPUT": str(output)}), patch.object(
                    selector, "cli_service", side_effect=ValueError("private Bearer fixture-token upstream")), redirect_stdout(io.StringIO()) as printed:
                self.assertEqual(selector.main(), 1)
            self.assertFalse(output.exists())
            self.assertEqual(json.loads(printed.getvalue())["reason"], "exact-runtime-instance-could-not-be-verified")
            self.assertNotIn("fixture-token", printed.getvalue())


if __name__ == "__main__":
    unittest.main()
