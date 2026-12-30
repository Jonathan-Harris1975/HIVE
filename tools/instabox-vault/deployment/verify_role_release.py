"""Validate metadata only for a reviewed Vault role release; never deploy or wake."""
import json
import re
import sys

from verify_oci_rehearsal import BASE_ENVS, config_check

GATES = {
    "CI", "CodeQL", "Security and repository quality", "Item 6 hardening",
    "Private vault package and synthetic contracts", "Private GnuPG runner tests",
}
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


def verify_gates(data, sha):
    if not re.fullmatch(r"[a-f0-9]{40}", sha):
        raise ValueError("Invalid source SHA")
    if not 1 <= data["total_count"] <= 100 or len(data["workflow_runs"]) != data["total_count"]:
        raise ValueError("Incomplete workflow run evidence")
    latest = {}
    for run in data["workflow_runs"]:
        if run["name"] not in GATES:
            continue
        if (run["head_sha"], run["event"], run["head_branch"]) != (sha, "push", "main"):
            raise ValueError("Wrong source workflow")
        order = (run["run_number"], run["run_attempt"])
        prior = latest.get(run["name"])
        if prior is None or order > prior[0]:
            latest[run["name"]] = order, run
    if set(latest) != GATES or any(
        (run["status"], run["conclusion"]) != ("completed", "success")
        for _, run in latest.values()
    ):
        raise ValueError("Exact source CI gates unavailable or not successful")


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
        verify_gates(data, sha)
        print("Exact main source and dedicated Vault CI gates verified.")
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
