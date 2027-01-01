"""Reconcile missed RAMS operational alerts from trusted GitHub run evidence.

Observe only; never dispatch a repair, change a workflow, or infer deployment
failure from a failed verification job. The existing webhook remains preferred.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from app.core.config import Settings
from app.services import sage_github_read
from app.core.work_custody import begin_work, finish_work
from app.services.ops_events import normalise_ops_event
from app.services.sage_ops_correlation import drain_pending_correlations
from app.storage.d1 import D1MetadataStore

log = logging.getLogger(__name__)
REPO = "Jonathan-Harris1975/RAMS"
REPO_ID = 1231842308
WORKFLOWS = {
    272592474: (".github/workflows/ci.yml", frozenset({"push"}), "ci"),
    297675863: (".github/workflows/koyeb-deployment-watch.yml", frozenset({"workflow_run", "workflow_dispatch"}), "watch"),
    462843446: (".github/workflows/ops-delivery-probe.yml", frozenset({"push", "workflow_dispatch"}), "probe"),
}
STATE_ID = "ops-reconciliation:RAMS"
LANE = "ops_workflow_reconciliation"
FAILURES = frozenset({"failure", "timed_out", "cancelled", "action_required", "startup_failure"})
PER_PAGE = 100
MAX_PAGES = 5


def event_for_run(run: dict[str, Any], workflow: int) -> dict[str, Any] | None:
    path, triggers, kind = WORKFLOWS[workflow]
    repo, head = run.get("repository"), run.get("head_repository")
    sha, run_id, attempt = run.get("head_sha"), run.get("id"), run.get("run_attempt")
    if (not isinstance(repo, dict) or repo.get("id") != REPO_ID
            or not isinstance(head, dict) or head.get("id") != REPO_ID
            or run.get("workflow_id") != workflow or run.get("path") != path
            or run.get("head_branch") != "main" or run.get("event") not in triggers
            or run.get("status") != "completed" or type(run_id) is not int or run_id <= 0
            or type(attempt) is not int or attempt <= 0
            or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha)):
        raise ValueError("Untrusted or incomplete workflow run")
    conclusion = run.get("conclusion")
    if conclusion not in FAILURES:
        return None
    # Reuse the CI producer's exact ID. Watch/probe events report the workflow
    # result only, not an inferred provider deployment or task failure.
    event_id = (f"github:{REPO}:{run_id}:{attempt}" if kind == "ci"
                else f"github-observation:RAMS:{kind}:{run_id}:{attempt}")
    title = {"ci": "RAMS GitHub Actions failed", "watch": "RAMS production verification did not pass",
             "probe": "RAMS operational alert delivery probe did not pass"}[kind]
    return normalise_ops_event({
        "event_id": event_id, "source": "github_actions", "service": "RAMS",
        "environment": "production", "severity": "critical" if kind == "ci" else "warning",
        "event_type": "ci_failed" if kind == "ci" else f"ops_{kind}_observation",
        "title": title, "summary": "Observed from the authenticated GitHub Actions run; inspect the linked run.",
        "status": "open", "release_id": sha, "occurred_at": run.get("updated_at"),
        "url": f"https://github.com/{REPO}/actions/runs/{run_id}",
        "details": {"repository": REPO, "workflowRunId": str(run_id), "runAttempt": str(attempt),
                    "workflowConclusion": conclusion, "observationOnly": True},
    })


def record_once(store: D1MetadataStore, event: dict[str, Any]) -> None:
    """Atomically insert an inbox event and independent observation receipt.

    Existing push receipt wins. A deleted inbox event is never resurrected by
    the fallback after its observation receipt exists.
    """
    event_id = "ops-event:" + event["event_id"]
    marker = "ops-workflow-observed:" + event["event_id"]
    now = datetime.now(UTC).isoformat()
    encoded = json.dumps(event, separators=(",", ":"))
    receipt = json.dumps({"event_id": event["event_id"], "release_id": event["release_id"],
                          "workflowRunId": event["details"]["workflowRunId"]}, separators=(",", ":"))
    result = store.query(
        """WITH unseen AS MATERIALIZED (
             SELECT 1 WHERE NOT EXISTS (SELECT 1 FROM hive_ecosystem_metadata WHERE id = ?)
           ), records(id,lane,source_type,source_id,title,url,metadata_json,created_at,updated_at) AS (
             VALUES (?, 'ops_events', ?, 'RAMS', ?, ?, ?, ?, ?),
                    (?, 'ops_workflow_reconciliation', 'workflow_observation_receipt', 'RAMS',
                     'Workflow observation receipt', NULL, ?, ?, ?)
           )
           INSERT INTO hive_ecosystem_metadata
           (id,lane,source_type,source_id,title,url,metadata_json,created_at,updated_at)
           SELECT records.* FROM records CROSS JOIN unseen
           WHERE records.lane <> 'ops_events' OR NOT EXISTS (
             SELECT 1 FROM hive_ecosystem_metadata AS prior
             WHERE prior.lane = 'ops_events' AND prior.source_id = 'RAMS'
             AND json_valid(prior.metadata_json)
             AND json_extract(prior.metadata_json, '$.source') = 'koyeb_deployment_watcher'
             AND CAST(json_extract(prior.metadata_json, '$.details.workflowRunId') AS TEXT) = ?
             AND json_extract(prior.metadata_json, '$.release_id') = ?
             AND ? = 'ops_watch_observation'
           )
           ON CONFLICT(id) DO NOTHING""",
        [marker, event_id, event["event_type"], event["title"], event["url"], encoded, now, now,
         marker, receipt, now, now, event["details"]["workflowRunId"], event["release_id"], event["event_type"]],
    )
    if result.get("ok") is not True:
        raise RuntimeError("Operational observation persistence unavailable")


def _get_json(client: httpx.Client, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    raw = bytearray()
    with client.stream("GET", f"https://api.github.com/repos/{REPO}/{path}", params=params) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes():
            raw.extend(chunk)
            if len(raw) > 4 * 1024 * 1024:
                raise ValueError("Workflow inventory exceeds response bound")
    body = json.loads(raw)
    if not isinstance(body, dict):
        raise ValueError("Malformed workflow response")
    return body


def reconcile(settings: Settings) -> None:
    store = D1MetadataStore(settings)
    token = sage_github_read.token(settings)
    if not store.enabled or not sage_github_read.configured(settings):
        raise RuntimeError("Operational reconciliation configuration unavailable")
    since = (datetime.now(UTC) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    counts = {"runs": 0, "observed_failures": 0}
    try:
        with httpx.Client(timeout=10, follow_redirects=False, trust_env=not sage_github_read.selected(settings), headers={
            "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "HIVE-Ops-Reconciliation/1.0",
        }) as raw_client:
            client = sage_github_read.wrap_sync(settings, raw_client)
            for workflow in WORKFLOWS:
                for page in range(1, MAX_PAGES + 1):
                    data = _get_json(client, f"actions/workflows/{workflow}/runs", {
                        "branch": "main", "status": "completed", "created": f">={since}",
                        "per_page": PER_PAGE, "page": page,
                    })
                    rows = data.get("workflow_runs")
                    if not isinstance(rows, list) or len(rows) > PER_PAGE:
                        raise ValueError("Malformed workflow inventory")
                    for run in rows:
                        if not isinstance(run, dict):
                            raise ValueError("Malformed workflow run")
                        # Ignore pull requests, schedules and other ungoverned triggers.
                        if run.get("event") not in WORKFLOWS[workflow][1]:
                            continue
                        event = event_for_run(run, workflow)
                        counts["runs"] += 1
                        if event is not None:
                            record_once(store, event)
                            counts["observed_failures"] += 1
                    if len(rows) < PER_PAGE:
                        break
                else:
                    raise ValueError("Workflow inventory page limit reached")
    except Exception:
        _state(store, "incomplete", counts)
        raise
    _state(store, "verified", counts)


def _state(store: D1MetadataStore, status: str, counts: dict[str, int]) -> None:
    result = store.upsert_metadata(item_id=STATE_ID, lane=LANE, source_type="workflow_scan",
        source_id="RAMS", title="RAMS operational alert reconciliation", url=None,
        metadata={"status": status, "observed_at": datetime.now(UTC).isoformat(),
                  "lookback_days": 7, **counts})
    if result.get("ok") is not True:
        raise RuntimeError("Workflow scan state not persisted")


async def _loop(settings: Settings) -> None:
    while True:
        try:
            lease = await begin_work(settings, "ops-reconciliation")
            if settings.ops_event_ingest_enabled:
                await asyncio.to_thread(reconcile, settings)
            if settings.hive_sage_ops_correlation_enabled:
                counts = await asyncio.to_thread(drain_pending_correlations, settings)
                log.info("SAGE operational correlation counts: %s", counts)
            # Never release on cancellation or an unknown thread outcome.
            await finish_work(settings, lease)
        except Exception as exc:
            # No API response body, credential, or repository payload in logs.
            log.warning("RAMS operational alert reconciliation held: %s", type(exc).__name__)
        await asyncio.sleep(300)


def start_ops_reconciliation(settings: Settings) -> asyncio.Task[None] | None:
    if settings.is_dev or not (settings.ops_event_ingest_enabled or settings.hive_sage_ops_correlation_enabled):
        return None
    return asyncio.create_task(_loop(settings))


async def stop_ops_reconciliation(task: asyncio.Task[None] | None) -> None:
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
