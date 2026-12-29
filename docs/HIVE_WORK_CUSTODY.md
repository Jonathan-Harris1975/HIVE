# Durable HIVE backend work custody (staged off)

HIVE is the operator interface, never a production routing dependency. This
integrates the backend half of the HIVE pause custody design. Keep MAST's
explicit HIVE pause refusal and current compute policy until the combined
session/work fence and always-online alerts are verified. The independent UI
session inventory in HIVE-UI #436 does not certify backend work.

## Contract

Only after the private HIVE→SAGE caller and authoritative custody receiver
are deployed and verified, set HIVE_WORK_CUSTODY_ENABLED=true and inject a
distinct 43–128 URL-safe HIVE_WORK_CUSTODY_TOKEN. It must not equal the HIVE
admin or operational event bearer. No credential or activation setting is
deployed by this PR; default false retains existing behavior. The client
calls exactly
`https://sage.jonathan-harris.online/v1/egress/hive/work-custody/{begin|finish}`,
POST bearer, with JSON `{version:1,workId,bootId,kind}`. Work ID and process
boot ID are independent 32-character lower hex identities; kind is
request or ops-reconciliation. The finish body additionally has terminal:true.
Receiver must atomically persist conditional begin/finish and respond HTTP
200 with exact JSON
`{ok:true,version:1,workId,bootId,kind,state:"admitted"|"finished"}`.
No redirects, caller-supplied host/path, credential fallback, blind retries
or unbounded response bodies. The SAGE side must bind HIVE caller identity
to the exact private service and boot and deny arbitrary cross-role access.
Never use this interface to authorize provider power.

An admitted HTTP request holds its durable lease through the last ASGI
response frame and actual app return (including BackgroundTasks). Before a
detached task is created, it is synchronously registered under that request
lease. A 202 response does not release the parent durable lease while
child work remains. Both repository improvement implementations and the
governed repository refresh require exact D1 terminal metadata readback;
the service wake ticket records a D1 terminal proof only on confirmed
ready. Monthly review must verify the same D1 claim owner, period and
terminal receipt. The background RAMS alert reconciliation loop begins an
independent lease for its real thread execution. A cancelled coroutine does
not release a potentially running thread. The optional paid-authority
process is uninstrumented, so it must remain inactive while this mode is
selected. Health-only GET/HEAD routes remain available without admission;
they cannot claim idle work.

Any failure, lost/ambiguous admission, incomplete response, unverified D1
terminal receipt, detached task cancellation or process restart retains
durable custody and blocks automated pause. Exact receipt reconciliation is
required before removing unknown leases; no TTL or arbitrary inactivity
timer. HIVE cannot infer durable custody from process-local active job maps
or a single recent health status.

## Acceptance before automatic pause

1. Verify actual SAGE receiver, sole HIVE instance and authenticated boot;
   reconcile any old durable claims and all pre-existing work before
   enabling. Do not equate a newly empty custody ledger with proven idle.
2. Exercise signed-in UI file/SSE chat, all direct private MAST/HIVE callers,
   repository refresh, improvement cancellation and D1 errors, service wake,
   monthly governance, reconciliation thread, and separate paid-authority
   inactivity. Verify durable lease count/readback throughout each exact
   operation and after response loss, restart and cancellation.
3. SAGE must coordinate authoritative UI freeze and atomic backend work
   freeze/boot token (or one joint store). Only after both inventories are
   durably empty and frozen may MAST persist its distinct provider pause
   epoch and one-shot control-plane claim; recheck new wake request,
   sole provider ownership and exact boot before provider mutation.
4. Owner login or due HIVE governance work uses MAST guarded cold-wake
   mailbox. Native Sleeping wake over private mesh remains unproved.
   After a verified new boot and authenticated readiness an exact original
   drain token may be released. Never reopen on stale local state or an
   unknown pause response.
5. Always-online SAGE operational event receipt must durably accept
   AIMS/MAST/GitHub events without reaching HIVE, then reconcile correlation
   idempotently on normal wake. No production schedule or required security
   coverage is removed. Only after real idle/active/billing and cold/warm
   acceptance may recurring pause be enabled.

All current flags and provider settings remain unchanged. This source
change alone is not proof that automatic pause is operational.

## Always-online alert backlog handoff

Optional HIVE_SAGE_OPS_CORRELATION_ENABLED=false by default. When enabled
together with existing recovery_signal_ingest_enabled, the ordinary HIVE
reconciliation loop reads bounded rows in the existing D1
ops_event_correlation lane, independently of initial event receipt. It
verifies the event ID, producer scope, exact pending revision and
authoritative ops_events row, invokes the existing observation-only
correlation (never repair/approval), then updates the pending marker only
if both exact metadata rows still match. Superseded, deleted, invalid or
unresolved events remain held. SAGE receipt independently preserves the
event and marker while HIVE is stopped.


## Authenticated local boot evidence (staged off)

`HIVE_POWER_CUSTODY_ENABLED=false` by default. When selected with valid existing
backend work custody and the separate paid-authority lane inactive, the exact
authenticated private `GET /v1/runtime/boot-custody` returns only
`{ok:true,version:1,bootId:<32 lower-hex>,workCustodyEnabled:true,paidAuthorityInactive:true}`
with `Cache-Control: no-store`. It never performs dependency or provider requests,
returns no credentials or operational data, and issues no power permission.
The process-local boot ID is the same one used in its durable work admission
leases. The single exact GET is exempt from work admission so MAST can inspect
a frozen boot without creating new work. Every other normal request, including
other methods, query or alias paths, is still subject to existing work admission.
MAST must independently verify current sole provider identity and private
application readiness and reconcile the authoritative SAGE gate before a
pause or release. A local boot response alone is never sufficient. Do not
enable this stage on its own or interpret it as completed cutover.
