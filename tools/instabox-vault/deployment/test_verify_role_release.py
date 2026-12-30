import copy
import unittest

from verify_role_release import GATES, ROLES, TRANSPORT_ENTRYPOINT, verify_config, verify_gates

SHA = "a" * 40
DIGEST = "sha256:" + "b" * 64


def gate_evidence():
    return {"total_count": len(GATES), "workflow_runs": [
        {"name": gate, "head_sha": SHA, "event": "push", "head_branch": "main",
         "run_number": 1, "run_attempt": 1, "status": "completed", "conclusion": "success"}
        for gate in sorted(GATES)
    ]}


def image(role):
    return [{
        "Id": DIGEST, "Os": "linux", "Architecture": "amd64",
        "Config": {
            "User": "10001:10001", "WorkingDir": "/opt/vault", "Env": ["PATH=/usr/bin"],
            "Labels": {"org.opencontainers.image.revision": SHA,
                       "org.opencontainers.image.source": "https://github.com/Jonathan-Harris1975/HIVE",
                       "org.hive.private-vault.role": ROLES[role]},
            "Entrypoint": ["python", "-I", "-B", "/opt/vault/crypto_bootstrap.py"]
            if role == "vault-crypto" else TRANSPORT_ENTRYPOINT[:],
            "Cmd": None,
        },
    }]


class RoleReleaseTests(unittest.TestCase):
    def test_exact_gates(self):
        verify_gates(gate_evidence(), SHA)

    def test_missing_failed_wrong_or_stale_gate(self):
        for field, value in (
            ("head_sha", "c" * 40), ("head_branch", "branch"), ("event", "pull_request"),
            ("status", "in_progress"), ("conclusion", "skipped"),
        ):
            data = gate_evidence()
            data["workflow_runs"][0][field] = value
            with self.assertRaises(ValueError):
                verify_gates(data, SHA)
        data = gate_evidence()
        data["workflow_runs"].pop()
        with self.assertRaises(ValueError):
            verify_gates(data, SHA)
        data = gate_evidence()
        later = copy.deepcopy(data["workflow_runs"][0])
        later.update(run_attempt=2, conclusion="failure")
        data["workflow_runs"].append(later)
        data["total_count"] += 1
        with self.assertRaises(ValueError):
            verify_gates(data, SHA)

    def test_exact_role_config(self):
        for role in ROLES:
            self.assertEqual(verify_config(image(role), role, SHA), DIGEST)

    def test_reject_wrong_role_root_entrypoint_secret_env_or_command(self):
        for field, value in (
            ("User", "0"), ("WorkingDir", "/app"), ("Entrypoint", ["python", "unknown.py"]),
            ("Env", ["PATH=/usr/bin", "HIVE_RUNTIME_VARIABLE=dummy"]), ("Cmd", ["different"]),
        ):
            data = image("vault-crypto")
            data[0]["Config"][field] = value
            with self.assertRaises(Exception):
                verify_config(data, "vault-crypto", SHA)
        with self.assertRaises(Exception):
            verify_config(image("vault-transport"), "vault-crypto", SHA)
        data = image("vault-transport")
        data[0]["Config"]["Entrypoint"][data[0]["Config"]["Entrypoint"].index("8000")] = "8080"
        with self.assertRaises(Exception):
            verify_config(data, "vault-transport", SHA)


if __name__ == "__main__":
    unittest.main()
