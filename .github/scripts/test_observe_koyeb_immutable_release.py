import copy
import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from observe_koyeb_immutable_release import observe, main, ObservationHeld
from select_verified_koyeb_instance import SelectionHeld

SID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
APP = "11111111-1111-1111-1111-111111111111"
DEP = "22222222-2222-2222-2222-222222222222"
INSTANCE = "33333333-3333-3333-3333-333333333333"
SHA = "a" * 40
REF = "registry.gitlab.com/jh-vault-infrastructure/hive-runtime@sha256:" + "b" * 64
AT = "2026-12-30T12:00:00Z"

class FixedProvider:
    def __init__(self, status="HEALTHY"):
        self.service = {
            "id": SID, "app_id": APP, "status": status,
            "latest_deployment_id": DEP,
            "active_deployment_id": DEP if status == "HEALTHY" else None,
            "paused_at": AT if status == "PAUSED" else None,
            "version": "fixture-1", "updated_at": AT,
            "state": {"desired_deployment": {"groups": [{"deployment_ids": [DEP]}]},
                      "auto_release": {"groups": []}},
        }
        self.deployment = {
            "id": DEP, "app_id": APP, "service_id": SID,
            "status": "HEALTHY" if status == "HEALTHY" else "STOPPED",
            "metadata": {"docker": {"resolved_digest": REF.split("@")[1]}},
            "definition": {
                "type": "WEB", "docker": {"image": REF, "privileged": False,
                    "command": "", "args": [], "entrypoint": [], "image_registry_secret": "fixture"},
                "regions": ["fra"], "instance_types": [{"type": "eSmall", "scopes": []}],
                "scalings": [{"min": 1, "max": 1, "scopes": []}],
                "ports": [{"port": 8000, "protocol": "tcp"}], "routes": [],
            },
        }
        self.instances = ([{"id": INSTANCE, "app_id": APP, "service_id": SID,
                            "status": "HEALTHY"}] if status == "HEALTHY" else [])
        self.calls = []
        self.service_reads = 0
        self.drift = False
        self.bad_membership = False

    def get(self, path):
        self.calls.append(path)
        if path == f"/v1/services/{SID}":
            self.service_reads += 1
            service = copy.deepcopy(self.service)
            if self.drift and self.service_reads == 2:
                service["version"] = "changed"
            return {"service": service}
        if path == f"/v1/deployments/{DEP}":
            return {"deployment": copy.deepcopy(self.deployment)}
        if path.startswith("/v1/instances?"):
            q = parse_qs(urlsplit(path).query)
            assert q["service_id"] == [SID]
            rows = copy.deepcopy(self.instances)
            if self.bad_membership and "deployment_id" in q:
                rows = []
            return {"instances": rows, "count": len(rows), "offset": 0}
        raise AssertionError("unexpected provider path")

class ImmutableObservationTests(unittest.TestCase):
    def verify(self, provider, expected=SHA, ref=REF, service_id=SID):
        return observe(service_id, SHA, ref, expected, get=provider.get, observed_at=AT)

    def test_ready_and_neutral_pending(self):
        for expected, outcome in [(SHA, "provider-image-ready"), ("c" * 40, "head-not-promoted")]:
            p = FixedProvider()
            result = self.verify(p, expected)
            self.assertEqual(result["state"], outcome)
            self.assertEqual(result["activeInstances"], 1)
            self.assertEqual(result["sourceSha"], SHA)
            self.assertEqual(result["expectedSha"], expected)
            self.assertIs(result["privateIngressVerified"], True)
            for name in ("sageGateVerified", "runtimeBootVerified", "d1PreflightVerified"):
                self.assertIs(result[name], False)
            self.assertEqual(len(result["providerReleaseHash"]), 64)
            self.assertNotIn("image_registry_secret", str(result))
            self.assertNotIn(INSTANCE, str(result))
            self.assertNotIn(SID, str(result))
            self.assertNotIn(DEP, str(result))

    def test_paused_zero_neutral_and_hash_stability(self):
        paused = self.verify(FixedProvider("PAUSED"))
        ready = self.verify(FixedProvider())
        self.assertEqual(paused["state"], "provider-image-standby")
        self.assertEqual(paused["activeInstances"], 0)
        self.assertEqual(paused["providerReleaseHash"], ready["providerReleaseHash"])

    def test_provider_paused_empty_desired_group_is_neutral(self):
        p = FixedProvider("PAUSED")
        p.service["state"]["desired_deployment"]["groups"] = [{"name": "default", "deployment_ids": []}]
        result = self.verify(p, expected="c" * 40)
        self.assertEqual(result["state"], "head-not-promoted")
        self.assertEqual(result["providerState"], "PAUSED")
        self.assertEqual(result["activeInstances"], 0)
        self.assertFalse(result["sageGateVerified"])
        # Empty groups cannot conceal live/foreign/duplicate deployments.
        for status, ids in [("HEALTHY", []), ("PAUSED", ["55555555-5555-5555-5555-555555555555"]),
                            ("PAUSED", [DEP, DEP]), ("PAUSED", None)]:
            p = FixedProvider(status)
            p.service["state"]["desired_deployment"]["groups"] = [{"deployment_ids": ids}]
            with self.assertRaisesRegex(ObservationHeld, "^service-desired-deployment-mismatch$"):
                self.verify(p)
        p = FixedProvider("PAUSED")
        p.service["state"]["desired_deployment"]["groups"] = [{"deployment_ids": []}]
        p.instances = copy.deepcopy(FixedProvider().instances)
        with self.assertRaisesRegex(ObservationHeld, "^paused-service-has-active-instances$"):
            self.verify(p)

    def test_conflicting_digest(self):
        p = FixedProvider()
        p.deployment["metadata"]["docker"]["resolved_digest"] = "sha256:" + "d" * 64
        with self.assertRaises(SelectionHeld):
            self.verify(p)

    def test_public_route_or_wrong_port_held(self):
        for key, value in [("routes", [{"port": 8000, "path": "/"}]),
                           ("ports", [{"port": 8000, "protocol": "http"}])]:
            p = FixedProvider()
            p.deployment["definition"][key] = value
            with self.assertRaises(SelectionHeld):
                self.verify(p)

    def test_wrong_image_and_sha_held(self):
        p = FixedProvider()
        p.deployment["provisioning_info"] = {"sha": "e" * 40}
        with self.assertRaises(SelectionHeld):
            self.verify(p)
        p = FixedProvider()
        p.deployment["definition"]["docker"]["image"] = REF + "-mutable"
        with self.assertRaises(SelectionHeld):
            self.verify(p)

    def test_provider_rollout_or_second_instance_held(self):
        p = FixedProvider()
        p.drift = True
        with self.assertRaises(SelectionHeld):
            self.verify(p)
        p = FixedProvider()
        p.instances += [{**p.instances[0], "id": "44444444-4444-4444-4444-444444444444", "status": "STOPPING"}]
        with self.assertRaises(SelectionHeld):
            self.verify(p)
        p = FixedProvider()
        p.bad_membership = True
        with self.assertRaises(SelectionHeld):
            self.verify(p)

    def test_paused_with_instance_and_active_git_watcher_held(self):
        p = FixedProvider("PAUSED")
        p.instances = copy.deepcopy(FixedProvider().instances)
        with self.assertRaises(SelectionHeld):
            self.verify(p)
        p = FixedProvider()
        p.service["state"]["auto_release"]["groups"] = [{"git_ref": "refs/heads/main"}]
        with self.assertRaises(SelectionHeld):
            self.verify(p)

    def test_invalid_service_or_tag_never_contacts_provider(self):
        for kwargs in ({"service_id": "hive"}, {"ref": REF.split("@")[0] + ":latest"}):
            p = FixedProvider()
            with self.assertRaises(SelectionHeld):
                self.verify(p, **kwargs)
            self.assertFalse(p.calls)

    def test_diagnostics_never_emit_provider_data(self):
        def denied(path):
            raise HTTPError("https://provider.example/private-fixture", 403, "fixture-private-message", {}, None)
        with self.assertRaisesRegex(ObservationHeld, "^service-read-http-403$"):
            observe(SID, SHA, REF, SHA, get=denied, observed_at=AT)
        env = {"HIVE_RUNTIME_RELEASE_MODE": "immutable", "KOYEB_SERVICE": SID,
               "KOYEB_TOKEN": "fixture-private-token", "HIVE_RUNTIME_IMAGE_SOURCE_SHA": SHA,
               "HIVE_RUNTIME_IMAGE_REF": REF, "EXPECTED_DEPLOYMENT_SHA": SHA}
        output = io.StringIO()
        with patch.dict("os.environ", env, clear=True), patch("observe_koyeb_immutable_release.provider_get", side_effect=lambda path, token: denied(path)), redirect_stdout(output):
            self.assertEqual(main(), 1)
        printed = output.getvalue()
        self.assertIn("service-read-http-403", printed)
        for private in (SID, SHA, REF, "fixture-private-token", "fixture-private-message", "provider.example"):
            self.assertNotIn(private, printed)

    def test_diagnostic_stages_remain_fail_closed(self):
        cases = [
            ("service-version-invalid", lambda p: p.service.pop("version")),
            ("service-app-identity-invalid", lambda p: p.service.pop("app_id")),
            ("service-state-not-stable", lambda p: p.service.update(status="UPDATING")),
            ("service-desired-deployment-mismatch", lambda p: p.service["state"]["desired_deployment"]["groups"][0].update(deployment_ids=[])),
            ("deployment-app-identity-mismatch", lambda p: p.deployment.pop("app_id")),
            ("deployment-resolved-digest-unverified", lambda p: p.deployment["metadata"]["docker"].update(resolved_digest="conflict")),
            ("deployment-private-routes-unverified", lambda p: p.deployment["definition"].update(routes=[{"port": 8000, "path": "/"}])),
            ("deployment-instance-membership-unverified", lambda p: setattr(p, "bad_membership", True)),
            ("service-epoch-changed", lambda p: setattr(p, "drift", True)),
        ]
        for reason, mutate in cases:
            with self.subTest(reason=reason):
                p = FixedProvider()
                mutate(p)
                with self.assertRaisesRegex(ObservationHeld, "^" + reason + "$"):
                    self.verify(p)

    def test_config_diagnostic_does_not_contact_provider(self):
        p = FixedProvider()
        with self.assertRaisesRegex(ObservationHeld, "^config-service-identity-invalid$"):
            self.verify(p, service_id="fixture-service-name")
        self.assertFalse(p.calls)

if __name__ == "__main__":
    unittest.main()
