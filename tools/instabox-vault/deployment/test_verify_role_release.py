import copy
import unittest

from verify_role_release import (
    DISPATCH_ACTORS, GATES, REPOSITORY, REPOSITORY_ID, ROLES,
    TRANSPORT_ENTRYPOINT, verify_config, verify_gates, verify_jobs,
)

SHA = "a" * 40
DIGEST = "sha256:" + "b" * 64


def gate_evidence(event="push", actor_id=205491236):
    repository = {"id": REPOSITORY_ID, "full_name": REPOSITORY}
    actor = {"id": actor_id, "login": DISPATCH_ACTORS.get(actor_id, "foreign")}
    rows = [
        {"name": name, "id": index + 1, "workflow_id": gate[0],
         "path": ".github/workflows/" + gate[1], "head_sha": SHA, "event": event,
         "head_branch": "main", "repository": repository.copy(), "head_repository": repository.copy(),
         "actor": actor.copy(), "triggering_actor": actor.copy(), "run_number": 1,
         "run_attempt": 1, "status": "completed", "conclusion": "success"}
        for index, (name, gate) in enumerate(sorted(GATES.items()))
    ]
    other = "workflow_dispatch" if event == "push" else "push"
    return {event: {"total_count": len(rows), "workflow_runs": rows},
            other: {"total_count": 0, "workflow_runs": []}}


def job_evidence(selected):
    results = {}
    for name, run in selected.items():
        rows = [{"name": job, "head_sha": SHA, "run_id": run["id"],
                 "run_attempt": run["attempt"], "status": "completed", "conclusion": "success"}
                for job in sorted(GATES[name][2])]
        results[(run["id"], run["attempt"])] = {"total_count": len(rows), "jobs": rows}
    return results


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
    def test_exact_push_owner_or_trusted_bot_dispatch_gates(self):
        for event, actor in (("push", 205491236), ("workflow_dispatch", 205491236), ("workflow_dispatch", 41898282)):
            selected = verify_gates(gate_evidence(event, actor), SHA)
            self.assertEqual(set(selected), set(GATES))
            jobs = job_evidence(selected)
            verify_jobs(selected, lambda i, a: jobs[i, a], SHA)

    def test_missing_failed_foreign_wrong_identity_or_stale_gate(self):
        for field, value in (
            ("head_sha", "c" * 40), ("head_branch", "branch"), ("event", "pull_request"),
            ("status", "in_progress"), ("conclusion", "skipped"), ("workflow_id", 123),
            ("path", ".github/workflows/untrusted.yml"), ("name", "untrusted"),
            ("head_repository", {"id": 123, "full_name": REPOSITORY}),
            ("repository", {"id": REPOSITORY_ID, "full_name": "foreign/repo"}),
            ("actor", {"id": 123, "login": "foreign"}),
            ("triggering_actor", {"id": 41898282, "login": "github-actions[bot]"}),
        ):
            data = gate_evidence("workflow_dispatch")
            data["workflow_dispatch"]["workflow_runs"][0][field] = value
            with self.assertRaises(ValueError):
                verify_gates(data, SHA)
        data = gate_evidence()
        data["push"]["workflow_runs"].pop()
        data["push"]["total_count"] -= 1
        with self.assertRaises(ValueError):
            verify_gates(data, SHA)
        data = gate_evidence()
        data["push"]["workflow_runs"].pop()
        with self.assertRaises(ValueError):
            verify_gates(data, SHA)

    def test_latest_across_events_and_duplicate_receipts(self):
        data = gate_evidence()
        later = copy.deepcopy(data["push"]["workflow_runs"][0])
        later.update(id=100, run_number=2, event="workflow_dispatch", conclusion="failure")
        data["workflow_dispatch"] = {"total_count": 1, "workflow_runs": [later]}
        with self.assertRaises(ValueError):
            verify_gates(data, SHA)
        later["conclusion"] = "success"
        self.assertIn({"id": 100, "attempt": 1}, verify_gates(data, SHA).values())
        later.update(id=1)
        with self.assertRaises(ValueError):
            verify_gates(data, SHA)
        later.update(id=100, run_number=1)
        with self.assertRaises(ValueError):
            verify_gates(data, SHA)

    def test_required_jobs_cannot_be_skipped_failed_missing_duplicated_or_wrong_run(self):
        selected = verify_gates(gate_evidence("workflow_dispatch", 41898282), SHA)
        jobs = job_evidence(selected)
        for field, value in (
            ("head_sha", "c" * 40), ("run_id", 123), ("run_attempt", 2),
            ("status", "in_progress"), ("conclusion", "skipped"),
        ):
            changed = copy.deepcopy(jobs)
            next(iter(changed.values()))["jobs"][0][field] = value
            with self.assertRaises(ValueError):
                verify_jobs(selected, lambda i, a: changed[i, a], SHA)
        for duplicate in (False, True):
            changed = copy.deepcopy(jobs)
            rows = next(iter(changed.values()))
            if duplicate:
                rows["jobs"].append(copy.deepcopy(rows["jobs"][0]))
            else:
                rows["jobs"].pop()
            rows["total_count"] = len(rows["jobs"])
            with self.assertRaises(ValueError):
                verify_jobs(selected, lambda i, a: changed[i, a], SHA)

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
