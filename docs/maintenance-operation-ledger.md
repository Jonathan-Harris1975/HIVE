# Maintenance operations and approval receipts

## Measurement contract

The existing lifecycle workflow now emits schema version 2. Version 1 snapshots
remain readable. The added `maintenance_events` are observations of genuine PR
operations; the workflow run itself is not an operation. Existing create-only R2
run/attempt storage preserves those observations. No new schedule is introduced.

`github:Jonathan-Harris1975/<repository>:pr:<number>` is the logical identity.
Retries, rebases, provider repairs and release checks retain that identity. Events
have a SHA-256 digest of canonical JSON excluding `event_id`. The report replays
all valid events deterministically, deduplicates identical observations and keeps
earlier interventions even when a later observation omits them.

The metric policy is `eligible-created-cohort-v1`: an ISO UTC week, selected by the
original PR creation time, with the right boundary excluded. The denominator is
**every eligible operation in that creation cohort**, including failed, cancelled,
superseded, pending and unknown operations. The numerator requires verified
autonomous terminal success, exact reviewed-head checks, the real merge SHA, and
verified deployment/runtime evidence for that merge SHA (or an explicit
policy-backed not-applicable receipt). An empty denominator is unavailable.

The report publishes broader all-operation counts, required-owner and unclassified
counts, carried operations outside the cohort, per-repository inventory coverage,
duplicate/invalid events and both eligible-work and all-work percentages. Missing
inventory, material unclassified work and invalid evidence prevent target
acceptance. A high numerical percentage with incomplete coverage is not accepted.

## Attributable producers

The trusted admission workflow publishes the *existing* local classifier's
result in its exact-head check output: head, base, policy digest, eligibility,
reason and sensitive paths. HIVE does not classify risk again. Original check
status descriptions and native merge control strings are unchanged.

The existing PR repair dispatcher records a `maintenance-origin-v1` receipt in its
reservation before contacting the provider and preserves it in subsequent
reservation updates. The receipt contains the original head/branch and real
GitHub run, attempt and trigger. The lifecycle collector independently re-reads
that exact run/attempt and verifies its repository, workflow path, trigger and
actor. An explicit owner repair request is operator assistance. A scheduled
dispatch establishes unattended *origin*, but cannot by itself establish provider
completion or absence of later intervention. Owner exact-head approval commands
are recorded as required-owner decisions when local policy requires them, and as
operator assistance for otherwise eligible work.

External Renovate authorship, bot tokens, `workflow_dispatch`, healthy snapshots
and accepted provider requests do not establish unattended terminal success.
Historical records without the full originating task and intervention chain
remain unknown. Provider completion receipts must preserve the original task and
source head separately from the repaired head before the operation can become a
verified autonomous completion. This is an operational prerequisite, not a reason
to relax the measurement or fabricate a 95% result.

The inspected RAMS webhook contract currently provides no authenticated mapping
from its trigger/request to a provider account, hosted session/message identity
or repaired commit. RAMS therefore persists the genuine dispatch/run/origin
context with provider identity explicitly unavailable and keeps uncertain
reservations fenced. Activating unattended terminal attribution requires that
supported account-scoped identity and result-to-repaired-head mapping; a trigger
fingerprint is not a provider account or a successful repair receipt.

## Review and outcome API

The existing authenticated API adds:

* `GET /v1/github-approvals/detail?repository=<canonical slug>&number=<PR>`:
  server-derived files, local risk receipt, exact checks/statuses and review
  findings. Impact, rollback or unresolved-review information that has no receipt
  is explicitly unavailable. Native repository controls retain merge authority.
* `POST /v1/github-approvals/decision`: existing fields plus
  `review_snapshot_id`, `expected_base_sha` and `expected_policy_version`.
  A durable snapshot has a 15-minute expiry. Submission authenticates the owner,
  reads the stored snapshot, re-reads current head/base/policy and checks, durably
  claims the decision, and rechecks PR tips before posting. Missing or changed
  mandatory evidence fails closed.
* `GET /v1/github-approvals/audit`: bounded authoritative reconciliation of up to
  20 recent decisions within a 25-second deadline. History completeness is
  explicit. Immutable D1 observations retain decision, merge and deployment as
  separate dimensions after the PR leaves the open queue.

An idempotent replay returns the historical receipt and its **current** validity.
A moved head, changed/missing policy, expiry, subsequent rejection or dismissal
cannot appear as a current approval. Uncertain accepted reviews reconcile using
the original correlation marker, actor, exact head, decision and bounded time.
Owner-authored command reconciliation requires one exact matching command; absent
or conflicting matches stay unresolved and never cause blind resubmission.
Historical validity at merge additionally requires the exact policy's trusted
admission receipt to have completed successfully between the owner decision and
the merge. Missing or later policy evidence remains unknown; approval expiry
after that verified merge does not erase the historical result.

The Production Manager collector accepts an exact `revision` for receipt reads.
Approval reconciliation supplies the actual merge SHA, including squash merges.
It never uses a newer unrelated healthy main to certify the earlier release.

## Rollout and recovery

Deploy compatible consumers before relying on new producer fields. Each
repository must publish a fresh local classification check before its PR can be
decided with the detail contract. Until then, the UI reports that evidence gap;
the established protected owner-command fallback remains governed by the same
repository policy. Do not invent or manually insert approval or provider success
records to clear it.

Normal report refresh and the existing lifecycle workflow collect the ledger.
For an ambiguous decision, refresh audit history and inspect the linked original
GitHub receipt. If evidence remains ambiguous, retain the durable claim and
resolve the precise identity mismatch rather than clicking approval repeatedly.

Rollback code through an ordinary protected PR. Version 1 data remains valid;
new fields can be ignored by older consumers. Preserve all D1 approval snapshots,
claims and observations and all R2 run evidence. There is no destructive migration
or new credential. Deployment failure remains visible independently of approval
and merge success.

## Bounded operator index

Weekly flat JSON is a compact, reader-bounded projection of the complete measurement. Raw lifecycle observations remain in the existing immutable run objects and durable owner receipts remain in D1; neither is deleted or rewritten by report generation. The index retains the fixed cohort counts, repository coverage, attribution totals and a digest of the persisted measurement. Raw observation histories and per-operation classification histories are not duplicated into the index. Legacy schema-1 ledgers remain readable when within the existing reader bound. An inconsistent compact measurement is unverified. For oversized completed weeks, run the protected-main Historical weekly report projection workflow with the exact ISO week. It recomputes the original measurement against the original ledger and observation time, refuses any difference, and creates a separate immutable compact projection bound to the source ETag, byte size and SHA-256. The original report and source evidence remain untouched. The live reader accepts the projection only while the retained source matches. The initial protected-main run targets 2026-W51; future historical weeks require explicit dispatch.
