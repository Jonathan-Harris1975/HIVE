# HIVE operational alerting

**Status:** Production-ready contract  
**Last reviewed:** 22 September 2026

HIVE is the central, redacted operational-event inbox for the ecosystem. It accepts trusted events from GitHub Actions, Koyeb deployment watchers, Cloudflare Pages watchers and runtime services, then exposes them to the authenticated HIVE-UI Ops page. This supplements provider email and does not depend on an email being noticed.

## Production configuration

```env
OPS_EVENT_INGEST_ENABLED=true
OPS_EVENT_INGEST_TOKEN={{ secret.OPS_EVENT_INGEST_TOKEN }}
OPS_EVENT_MEMORY_LIMIT=200
```

The token must be unique, at least 32 characters and separate from `ADMIN_BEARER_TOKEN`. With D1 enabled, events are persisted in the `ops_events` lane. Without D1, the bounded in-memory queue remains available but is cleared by redeployment.

## Endpoints

| Endpoint | Authentication | Purpose |
|---|---|---|
| `POST /v1/ops/events` | Dedicated event token | Accept a bounded operational event |
| `GET /v1/system/ops-events` | HIVE admin bearer | List recent redacted events for HIVE-UI |
| `DELETE /v1/system/ops-events?event_id={id}` | HIVE admin bearer | Delete one event from the operational inbox |
| `DELETE /v1/system/ops-events?clear_all=true` | HIVE admin bearer | Delete all events from the operational inbox |

Payloads are size-bounded and keys resembling credentials, tokens or passwords are redacted before storage. Event senders must never include logs, prompts, request bodies or secret values.

Deletion is available only through the authenticated HIVE-UI operator controls. It removes the selected inbox event from HIVE's in-memory queue and, when enabled, the D1 `ops_events` lane; provider-side run/deployment records are unaffected. Clearing the inbox is irreversible.

## Repository secrets

Add these GitHub Actions secrets to every governed repository:

- `OPS_ALERT_WEBHOOK_URL`, set to the production HIVE API plus `/v1/ops/events`
- `OPS_ALERT_WEBHOOK_TOKEN`, matching the HIVE ingest token

Koyeb-backed repositories also require `KOYEB_TOKEN` and `KOYEB_SERVICE` for the post-CI deployment watcher. `KOYEB_SERVICE` should be the exact `app/service` reference or service identifier accepted by the Koyeb CLI.

For HIVE's automatic `main` watcher these values are mandatory. If either is absent, the workflow lists only the missing variable name and exits non-zero; exact-SHA verification, retained attestation and downstream smoke cannot be presented as green. Run `PYTHONPATH=backend python -m pytest backend/tests/test_release_workflow_contracts.py -q` for deterministic checks without live provider credentials.

## RAMS central alert fallback

When ingestion is enabled in production, HIVE polls the fixed RAMS CI, Koyeb verification and informational probe workflow identities via GitHub's read-only Actions API every five minutes, using the existing HIVE GitHub credential. It accepts only completed same-repository `main` runs from the allowed trigger types and retains the latest seven-day created-run window. A bounded incomplete inventory is reported as incomplete, not healthy. The D1 `ops_workflow_reconciliation` lane holds the scan status and atomic observation receipts independently of the inbox. Existing push events win; clearing an observed inbox event does not recreate it on the next sweep. CI uses the sender's stable ID; a watcher observation suppresses itself if matching provider evidence is already present. This fallback records observed workflow failures only; it neither claims Koyeb failure nor dispatches an agent. The existing protected repair workflows remain authoritative. The RAMS push token still needs configuration if direct sender acknowledgement is required.

## Failure behaviour

Notification jobs are `continue-on-error`: alert delivery can never turn a successful build red or hide the original failing job. Watchers use provider APIs/CLIs, bounded polling and stable event IDs so retries do not create a confetti storm of duplicates.

The deployment watcher itself is not non-blocking. Its Koyeb configuration check and expected-SHA watch are mandatory release verification; only the separate alert transport may fail without replacing the underlying result.

## Operator response

1. Open HIVE-UI `/ops` and inspect the event card.
2. Follow the provider run/deployment link.
3. Confirm the affected production service and release identifier.
4. Roll back or correct the configuration without disabling readiness gates.
5. Retain the event and provider evidence with the release record.

### Independent repository GitHub alert route (staged, default off)

Enable repository variable `OPS_EVENT_GITHUB_SAGE_ENABLED=true` only after the exact repository-specific SAGE GitHub producer scope and durable receipt are verified. Bind this repository's dedicated credential as `OPS_EVENT_GITHUB_TOKEN` in the existing protected workflow environment; do not reuse runtime, operator, other repository, or legacy tokens. Only selected mode sends to the fixed SAGE /v1/ops/events URL and requires exact HTTP 202, boolean accepted/persisted/ok and matching event identity. An unverified outcome is held; no redirect, automatic retry, direct-origin fallback or historical replay. Existing workflow failure remains authoritative. Observation-only events keep original open status, and no new repair authority is granted.
