"""Validate metadata only for a reviewed Vault role release; never deploy or wake."""
import json
import re
import sys
from pathlib import Path

from verify_oci_rehearsal import BASE_ENVS, config_check

REPOSITORY = "Jonathan-Harris1975/HIVE"
REPOSITORY_ID = 1262518964
DISPATCH_ACTORS = {205491236: "Jonathan-Harris1975", 41898282: "github-actions[bot]"}
GATES = {
    "CI": (297128470, "ci.yml", {"Lint, type and security checks", "Release gate (exact SHA)", "ci-gate"}),
    "CodeQL": (360489194, "codeql.yml", {"Analyze (python)", "Analyze (actions)", "CodeQL security alert gate"}),
    "Security and repository quality": (367543875, "security.yml", {
        "Trivy, Gitleaks and actionlint", "Hadolint and ShellCheck", "Lychee link integrity", "OpenSSF Scorecard"}),
    "Item 6 hardening": (375082312, "item6-hardening.yml", {"Item 6 / Renovate config", "zizmor"}),
    "Private vault package and synthetic contracts": (461521408, "private-vault-packaging.yml", {"synthetic", "images"}),
    "Private GnuPG runner tests": (461500635, "instabox-vault-tests.yml", {"synthetic"}),
}
EVENTS = {"push", "workflow_dispatch"}
ROLES = {
    "vault-crypto": "crypto-service-bootstrap",
    "vault-transport": "transport",
}
TRANSPORT_ENTRYPOINT = [
    "python", "-I", "-B", "-m", "uvicorn", "--app-dir", "/opt/vault",
    "--http", "h11", "--h11-max-incomplete-event-size", "8192", "--host",
    "0.0.0.0", "--port", "8000", "--workers", "1", "--ws", "none",
    "--no-proxy-headers", "--no-access-log", "--limit-concurrency", "8",
    "--timeout-keep-alive", "2", "transport_service:app",
]


def exact_repository(row):
    return row.get("id") == REPOSITORY_ID and row.get("full_name") == REPOSITORY


def positive_integer(value):
    return type(value) is int and value > 0


def dispatch_actor_ok(run):
    actor = run.get("actor") or {}
    trigger = run.get("triggering_actor") or {}
    return (actor.get("id") in DISPATCH_ACTORS
            and actor.get("login") == DISPATCH_ACTORS[actor["id"]]
            and trigger.get("id") == actor["id"]
            and trigger.get("login") == actor["login"])


def verify_gates(data, sha):
    if not re.fullmatch(r"[a-f0-9]{40}", sha) or set(data) != EVENTS:
        raise ValueError("Invalid source SHA or event evidence")
    latest, ids, orders = {}, set(), set()
    for event, batch in data.items():
        if not 0 <= batch["total_count"] <= 100 or len(batch["workflow_runs"]) != batch["total_count"]:
            raise ValueError("Incomplete workflow run evidence")
        for run in batch["workflow_runs"]:
            if (run["head_sha"], run["event"], run["head_branch"]) != (sha, event, "main"):
                raise ValueError("Wrong source workflow")
            if not exact_repository(run["repository"]) or not exact_repository(run["head_repository"]):
                raise ValueError("Wrong workflow repository")
            identity = run["id"]
            if not positive_integer(identity) or identity in ids:
                raise ValueError("Duplicate or invalid workflow run")
            ids.add(identity)
            if run["name"] not in GATES:
                if (run["workflow_id"] in {value[0] for value in GATES.values()}
                        or run["path"] in {".github/workflows/" + value[1] for value in GATES.values()}):
                    raise ValueError("Gate workflow name mismatch")
                continue
            workflow_id, filename, _ = GATES[run["name"]]
            if run["workflow_id"] != workflow_id or run["path"] != ".github/workflows/" + filename:
                raise ValueError("Gate workflow identity mismatch")
            if event == "workflow_dispatch" and not dispatch_actor_ok(run):
                raise ValueError("Foreign or unauthenticated dispatch actor")
            order = (run["run_number"], run["run_attempt"])
            if not all(positive_integer(n) for n in order) or (workflow_id, order) in orders:
                raise ValueError("Duplicate or invalid workflow run order")
            orders.add((workflow_id, order))
            prior = latest.get(run["name"])
            if prior is None or order > prior[0]:
                latest[run["name"]] = order, run
    if set(latest) != set(GATES) or any(
        (run["status"], run["conclusion"]) != ("completed", "success")
        for _, run in latest.values()
    ):
        raise ValueError("Exact source CI gates unavailable or not successful")
    return {name: {"id": run["id"], "attempt": run["run_attempt"]} for name, (_, run) in sorted(latest.items())}


def verify_jobs(selected, read_jobs, sha):
    if set(selected) != set(GATES):
        raise ValueError("Missing selected CI gate")
    for name, run in selected.items():
        required_jobs = GATES[name][2]
        if not positive_integer(run["id"]) or not positive_integer(run["attempt"]):
            raise ValueError("Invalid selected CI gate identity")
        data = read_jobs(run["id"], run["attempt"])
        if not 0 < data["total_count"] <= 100 or len(data["jobs"]) != data["total_count"]:
            raise ValueError("Incomplete workflow job evidence")
        passed, names = set(), set()
        for job in data["jobs"]:
            if (job["run_id"], job["run_attempt"], job["head_sha"]) != (run["id"], run["attempt"], sha):
                raise ValueError("Workflow job identity mismatch")
            if job["name"] in names:
                raise ValueError("Duplicate workflow job name")
            names.add(job["name"])
            if (job["status"], job["conclusion"]) == ("completed", "success"):
                passed.add(job["name"])
        if not required_jobs <= passed:
            raise ValueError("Required executed workflow jobs unavailable or not successful")


def verify_config(data, role, sha):
    if role not in ROLES or not re.fullmatch(r"[a-f0-9]{40}", sha):
        raise ValueError("Invalid role or source")
    image, = data
    image_id = image["Id"]
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
        raise ValueError("Invalid image identity")
    config = image["Config"]
    config_check(
        {"os": image["Os"], "architecture": image["Architecture"], "config": config},
        ROLES[role], sha
    )
    if config.get("Cmd") not in (None, []):
        raise ValueError("Unexpected command override")
    if any(key.split("=", 1)[0] not in BASE_ENVS for key in config["Env"]):
        raise ValueError("Unexpected build environment")
    if role == "vault-transport" and config["Entrypoint"] != TRANSPORT_ENTRYPOINT:
        raise ValueError("Unexpected transport entrypoint")
    return image_id


def main():
    mode, sha = sys.argv[1:3]
    data = json.load(sys.stdin)
    if mode == "gates":
        print(json.dumps(verify_gates(data, sha), sort_keys=True))
    elif mode == "jobs":
        directory = Path(sys.argv[3])

        def read_jobs(run_id, attempt):
            return json.loads((directory / f"{run_id}-{attempt}.json").read_text())

        verify_jobs(data, read_jobs, sha)
        print("Exact source CI and executed role jobs verified.")
    elif mode == "config":
        print(verify_config(data, sys.argv[3], sha))
    else:
        raise ValueError("Invalid verification mode")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # Docker metadata or provider responses are never printed on failure.
        sys.exit("Vault role release metadata failed verification.")
