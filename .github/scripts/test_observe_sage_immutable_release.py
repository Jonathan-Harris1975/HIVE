import copy
import io
import json
import unittest
from datetime import UTC, datetime, timedelta
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from observe_sage_immutable_release import AUDIENCE, OBSERVE, Held, observe

NOW = datetime.now(UTC)
SOURCE = "a" * 40
MAIN = "b" * 40
DIGEST = "sha256:" + "c" * 64
REF = "registry.gitlab.com/jh-vault-infrastructure/hive-runtime@" + DIGEST
ENV = {"HIVE_RUNTIME_RELEASE_MODE": "immutable", "HIVE_RUNTIME_IMAGE_SOURCE_SHA": SOURCE,
       "HIVE_RUNTIME_IMAGE_REF": REF, "EXPECTED_DEPLOYMENT_SHA": MAIN,
       "GITHUB_REF": "refs/heads/main", "GITHUB_SHA": MAIN,
       "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "bootstrap-private-only",
       "ACTIONS_ID_TOKEN_REQUEST_URL": "https://pipelines.actions.githubusercontent.com/fixture?api-version=2.0"}
BODY = {"version": 1, "kind": "hive-immutable-provider-observation", "sourceSha": SOURCE, "expectedSha": MAIN,
        "manifestDigest": DIGEST, "serviceIdentityVerified": True, "deploymentIdentityVerified": True,
        "providerReleaseHash": "d" * 64, "observedAt": NOW.isoformat(), "state": "head-not-promoted",
        "providerState": "HEALTHY", "activeInstances": 1, "privateIngressVerified": True,
        "sageGateVerified": False, "runtimeBootVerified": False, "d1PreflightVerified": False}


class Reply(io.BytesIO):
    def __init__(self, url, value, headers=None):
        super().__init__(json.dumps(value).encode())
        self.status = 200
        self.url = url
        self.headers = {"Content-Type": "application/json", "x-sage-hive-observation": "v1"} if headers is None else headers

    def geturl(self):
        return self.url


class Fixture:
    def __init__(self, body=None, denied=False):
        self.body = copy.deepcopy(BODY if body is None else body)
        self.calls = []
        self.denied = denied

    def open(self, req, timeout):
        self.calls.append(req.full_url)
        assert req.get_method() == "GET" and req.data is None
        if len(self.calls) == 1:
            url = urlsplit(req.full_url)
            assert url.hostname == "pipelines.actions.githubusercontent.com"
            assert parse_qs(url.query)["audience"] == [AUDIENCE]
            assert req.get_header("Authorization") == "Bearer bootstrap-private-only"
            return Reply(req.full_url, {"value": "fixture.token.signature"})
        assert req.full_url == OBSERVE
        assert req.get_header("Authorization") == "Bearer fixture.token.signature"
        if self.denied == "native":
            raise HTTPError(req.full_url, 503, "private-provider-error",
                            {"x-sage-hive-observation": "v1", "Content-Type": "application/json"},
                            io.BytesIO(b'{"ok":false,"code":"native_provider_http_403"}'))
        if self.denied:
            raise HTTPError(req.full_url, 503, "private-provider-error", {}, None)
        return Reply(req.full_url, self.body)


class SageObservationTests(unittest.TestCase):
    def test_exact_pins_and_separate_current_main_observation(self):
        f = Fixture()
        self.assertEqual(observe(ENV, f, now=NOW), BODY)
        self.assertEqual(len(f.calls), 2)

    def test_known_paused_or_ready_exact_source(self):
        env = {**ENV, "EXPECTED_DEPLOYMENT_SHA": SOURCE, "GITHUB_SHA": SOURCE}
        for status, count, state in [("HEALTHY", 1, "provider-image-ready"), ("PAUSED", 0, "provider-image-standby")]:
            f = Fixture({**BODY, "expectedSha": SOURCE, "providerState": status, "activeInstances": count, "state": state})
            self.assertEqual(observe(env, f, now=NOW)["state"], state)

    def test_malformed_and_superseded_configuration_no_request(self):
        for changes in [{"GITHUB_SHA": SOURCE}, {"GITHUB_REF": "refs/heads/pr"}, {"HIVE_RUNTIME_RELEASE_MODE": "git"},
                        {"HIVE_RUNTIME_IMAGE_REF": "latest"}, {"ACTIONS_ID_TOKEN_REQUEST_URL": "https://evil.invalid"},
                        {"ACTIONS_ID_TOKEN_REQUEST_URL": ENV["ACTIONS_ID_TOKEN_REQUEST_URL"] + "&audience=other"}]:
            f = Fixture()
            with self.assertRaises(Held):
                observe({**ENV, **changes}, f, now=NOW)
            self.assertFalse(f.calls)

    def test_sage_denial_no_direct_fallback_or_private_detail(self):
        f = Fixture(denied=True)
        with self.assertRaisesRegex(Held, "^sage-http-503$"):
            observe(ENV, f, now=NOW)
        self.assertEqual(len(f.calls), 2)

    def test_sage_projects_only_fixed_native_authorization_denial(self):
        f = Fixture(denied="native")
        with self.assertRaisesRegex(Held, "^sage-native-provider-http-403$"):
            observe(ENV, f, now=NOW)
        self.assertEqual(len(f.calls), 2)

    def test_mismatch_stale_or_overclaimed_observation_is_rejected(self):
        for changes in [{"sourceSha": MAIN}, {"expectedSha": SOURCE}, {"state": "provider-image-ready"},
                        {"manifestDigest": "sha256:" + "f" * 64}, {"activeInstances": True},
                        {"activeInstances": 2}, {"providerState": "STARTING"}, {"runtimeBootVerified": True},
                        {"d1PreflightVerified": True}, {"sageGateVerified": True}, {"extra": "unexpected"},
                        {"observedAt": (NOW - timedelta(seconds=91)).isoformat()},
                        {"observedAt": (NOW + timedelta(seconds=6)).isoformat()}]:
            f = Fixture({**BODY, **changes})
            with self.assertRaises(Held):
                observe(ENV, f, now=NOW)
            self.assertEqual(len(f.calls), 2)


if __name__ == "__main__":
    unittest.main()
