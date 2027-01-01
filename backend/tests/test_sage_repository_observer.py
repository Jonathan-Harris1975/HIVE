import datetime as dt
import json
import unittest

from app.services.sage_repository_evidence import project_sage_evidence

NOW = dt.datetime(2027, 1, 1, 12, tzinfo=dt.UTC)
REV = "a" * 40
AT = "2027-01-01T11:00:00+00:00"
IDENTITY = "12345678-1234-1234-1234-123456789ab"
DIGEST = "f" * 64
CI = {"schema": "sage-ci-evidence/v1", "repository_id": 1514336855, "revision": REV, "observed_at": AT,
      "checks": {name: {"run_id": n, "attempt": 1, "result": "success"}
                 for n, name in enumerate(("ci.yml", "security.yml", "private-sast.yml"), 1)},
      "ci_status": "passed", "deployment_status": "unverified", "native_protected_auto_merge": "unverified"}
NATIVE = {"schema": "sage-native-deployment-evidence/v1", "revision": REV, "observed_at": AT,
          "proof_method": "approved_reproducible_module_sha256",
          "workers": {name: {"deployment_id": IDENTITY + str(n), "version_id": IDENTITY + str(n),
                              "commit_sha": REV, "percentage": 100,
                              "deployed_module_sha256": DIGEST, "approved_module_sha256": DIGEST}
                      for n, name in enumerate(("sage-edge", "hive-sage", "rams-sage-staging"), 1)}}


def row(kind, receipt):
    return {"kind": kind, "receipt_json": json.dumps(receipt),
            "producer_run_id": "505" if kind == "ci" else None,
            "producer_run_attempt": 1 if kind == "ci" else None}


class TestSageObserver(unittest.TestCase):
    def test_missing_and_stale(self):
        for rows in ([], [row("ci", {**CI, "observed_at": "2026-12-29T11:00:00Z"})],
                     [row("ci", {**CI, "deployment_status": "passed"})],
                     [row("ci", CI), row("ci", CI)], [{**row("ci", CI), "producer_run_id": None}]):
            result = project_sage_evidence(rows, NOW)
            self.assertEqual(result["ci_status"], "unverified")
            self.assertEqual(result["deployment_status"], "unverified")

    def test_exact_evidence_is_as_of_only(self):
        result = project_sage_evidence([row("ci", CI), row("native", NATIVE)], NOW)
        self.assertEqual(result["ci_status"], "verified_as_of")
        self.assertEqual(result["deployment_status"], "verified_as_of")
        self.assertTrue(result["observer_only"])
        self.assertEqual(result["native_protected_auto_merge"], "unverified")

    def test_cross_revision_and_partial_native(self):
        different = "b" * 40
        native = {**NATIVE, "revision": different, "workers": {
            name: {**worker, "commit_sha": different} for name, worker in NATIVE["workers"].items()}}
        result = project_sage_evidence([row("ci", CI), row("native", native)], NOW)
        self.assertEqual(result["deployment_status"], "revision_mismatch")
        result = project_sage_evidence([row("ci", CI), row("native", {**NATIVE, "workers": {}})], NOW)
        self.assertEqual(result["deployment_status"], "unverified")


    def test_native_module_mismatch_held(self):
        bad = {**NATIVE, "workers": {**NATIVE["workers"], "hive-sage":
              {**NATIVE["workers"]["hive-sage"], "approved_module_sha256": "e" * 64}}}
        self.assertEqual(project_sage_evidence([row("ci", CI), row("native", bad)], NOW)["deployment_status"], "unverified")

    def test_native_version_alias_rejected(self):
        bad = {**NATIVE, "workers": {**NATIVE["workers"], "hive-sage":
              {**NATIVE["workers"]["hive-sage"], "version_id": NATIVE["workers"]["sage-edge"]["version_id"]}}}
        self.assertEqual(project_sage_evidence([row("ci", CI), row("native", bad)], NOW)["deployment_status"], "unverified")
