"""Bounded, independent SAGE observer evidence. No repair/release authority."""
from __future__ import annotations

import datetime as dt
import json
import re
from typing import Any

SHA = re.compile(r"[a-f0-9]{40}")
DIGEST = re.compile(r"[a-f0-9]{64}")
RUN = re.compile(r"[1-9][0-9]{0,15}")
UUID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
WORKERS = {"sage-edge", "hive-sage", "rams-sage-staging"}
CHECKS = {"ci.yml", "security.yml", "private-sast.yml"}


def _exact(value: Any, keys: set[str]) -> bool:
    return isinstance(value, dict) and set(value) == keys


def _revision(value: Any) -> bool:
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def _fresh(value: Any, now: dt.datetime, hours: int) -> bool:
    try:
        if not isinstance(value, str) or not value.endswith(("Z", "+00:00")):
            return False
        observed = dt.datetime.fromisoformat(value)
        return dt.timedelta(0) <= now - observed <= dt.timedelta(hours=hours)
    except ValueError:
        return False


def _ci(value: Any, now: dt.datetime) -> bool:
    if not _exact(value, {"schema", "repository_id", "revision", "observed_at", "checks", "ci_status",
                          "deployment_status", "native_protected_auto_merge"}):
        return False
    if (value["schema"] != "sage-ci-evidence/v1" or value["repository_id"] != 1514336855
            or not _revision(value["revision"]) or not _fresh(value["observed_at"], now, 30)
            or value["ci_status"] != "passed" or value["deployment_status"] != "unverified"
            or value["native_protected_auto_merge"] != "unverified" or not _exact(value["checks"], CHECKS)):
        return False
    runs = value["checks"].values()
    return all(_exact(run, {"run_id", "attempt", "result"}) and run["result"] == "success"
               and all(type(run[key]) is int and 0 < run[key] < 2**53 for key in ("run_id", "attempt"))
               for run in runs) and len({run["run_id"] for run in runs}) == 3


def _native(value: Any, now: dt.datetime) -> bool:
    if not _exact(value, {"schema", "revision", "observed_at", "proof_method", "workers"}):
        return False
    if (value["schema"] != "sage-native-deployment-evidence/v1" or value["proof_method"] != "approved_reproducible_module_sha256" or not _revision(value["revision"])
            or not _fresh(value["observed_at"], now, 24) or not _exact(value["workers"], WORKERS)):
        return False
    return all(_exact(worker, {"deployment_id", "version_id", "commit_sha", "percentage", "deployed_module_sha256", "approved_module_sha256"})
               and worker["commit_sha"] == value["revision"]
               and isinstance(worker["deployed_module_sha256"], str) and DIGEST.fullmatch(worker["deployed_module_sha256"])
               and worker["approved_module_sha256"] == worker["deployed_module_sha256"]
               and type(worker["percentage"]) is int and worker["percentage"] == 100
               and all(isinstance(worker[key], str) and UUID.fullmatch(worker[key]) for key in
                       ("deployment_id", "version_id")) for worker in value["workers"].values()) and all(
                   len({worker[key] for worker in value["workers"].values()}) == len(WORKERS)
                   for key in ("deployment_id", "version_id"))


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate receipt key")
        result[key] = value
    return result


def project_sage_evidence(rows: list[dict[str, Any]], now: dt.datetime) -> dict[str, Any]:
    """As-observed evidence, explicitly never equivalent to current main or release approval."""
    result: dict[str, Any] = {"repository": "SAGE", "observer_only": True, "ci_status": "unverified",
                              "deployment_status": "unverified", "native_protected_auto_merge": "unverified",
                              "native_scope": sorted(WORKERS), "ci": None, "deployment": None}
    if len(rows) > 2:
        return result
    seen: set[str] = set()
    for row in rows:
        if not _exact(row, {"kind", "receipt_json", "producer_run_id", "producer_run_attempt"}) or not isinstance(row["kind"], str) or row["kind"] not in {"ci", "native"} or row["kind"] in seen:
            return {**result, "ci_status": "unverified", "deployment_status": "unverified",
                    "ci": None, "deployment": None}
        seen.add(row["kind"])
        try:
            if not isinstance(row["receipt_json"], str) or len(row["receipt_json"]) > 4096:
                continue
            value = json.loads(row["receipt_json"], object_pairs_hook=_no_duplicates)
        except (ValueError, TypeError):
            continue
        if (row["kind"] == "ci" and _ci(value, now)
                and isinstance(row["producer_run_id"], str) and RUN.fullmatch(row["producer_run_id"])
                and int(row["producer_run_id"]) < 2**53 and type(row["producer_run_attempt"]) is int
                and 0 < row["producer_run_attempt"] < 2**53):
            result["ci_status"] = "verified_as_of"
            result["ci"] = {"revision": value["revision"], "observed_at": value["observed_at"],
                            "producer_run_id": row["producer_run_id"], "producer_run_attempt": row["producer_run_attempt"]}
        if (row["kind"] == "native" and _native(value, now)
                and row["producer_run_id"] is None and row["producer_run_attempt"] is None):
            result["deployment_status"] = "verified_as_of"
            result["deployment"] = {"revision": value["revision"], "observed_at": value["observed_at"]}
    if result["ci"] and result["deployment"] and result["ci"]["revision"] != result["deployment"]["revision"]:
        result["deployment_status"] = "revision_mismatch"
    return result
