import copy
import unittest
from verify_private_hive_image_evidence import (
    DISPATCH_ACTORS, GATES, REPOSITORY, REPOSITORY_ID, verify_gates, verify_jobs,
)

SHA = "a" * 40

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


class HiveReleaseEvidenceTests(unittest.TestCase):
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

    def test_required_job_must_be_executed(self):
        selected = verify_gates(gate_evidence("workflow_dispatch", 41898282), SHA)
        jobs = job_evidence(selected)
        job = next(iter(jobs.values()))["jobs"][0]
        job["conclusion"] = "skipped"
        with self.assertRaises(ValueError):
            verify_jobs(selected, lambda i, a: jobs[i, a], SHA)

    def test_wrong_job_head_is_denied(self):
        selected = verify_gates(gate_evidence(), SHA)
        jobs = job_evidence(selected)
        next(iter(jobs.values()))["jobs"][0]["head_sha"] = "c" * 40
        with self.assertRaises(ValueError):
            verify_jobs(selected, lambda i, a: jobs[i, a], SHA)


if __name__ == "__main__":
    unittest.main()
