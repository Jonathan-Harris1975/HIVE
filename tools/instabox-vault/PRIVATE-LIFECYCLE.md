# Staged Vault lifecycle admission (not enabled)

The two private Eco runtimes remain independent of ordinary HIVE logins. Their existing
`/readyz` checks mean only local process configuration, not authenticated custody
connectivity, export availability, durable drain or permission to pause. Do not pause
either service based on those checks, this document or a process-local response.

## What this foundation supplies

- Both private images expose only an exact default-off control contract
  `GET /admin/lifecycle`, `POST /admin/lifecycle/open`, and
  `POST /admin/lifecycle/drain` when an operator explicitly configures
  `HIVE_VAULT_LIFECYCLE_ENABLED=1` and a dedicated private lifecycle-only
  `HIVE_VAULT_LIFECYCLE_TOKEN` scoped to that instance. No token has been created
  or provisioned; crypto and transport must have independent tokens, not reused
  data, browser, provider, Access, SAGE custody or approval secrets. The separate
  `HIVE_VAULT_PEER_PROBE_TOKEN` is a challenge-only credential shared solely
  between crypto and transport, distinct from both lifecycle and all configured
  data/approval credentials. MAST never receives the peer token. The runtime
  rejects reuse of another configured credential. Malformed activation fails closed.
- Exact POST body is `{"boot_id":"<32 hex>","intent_id":"<32 hex>"}`; the boot ID
  changes on each restart. No caller-selected URLs, service names, secrets or
  document data. Metadata responses are no-store and disclose no payloads.
- On opted-in boot, admission is closed until the controller opens that exact boot
  under its exact intent. Drain closes admission atomically before reporting
  active counts. The crypto instance shares the gate across ingress seal/claim/
  store, direct owner-release, and the entire outbound control-session thread
  (including receipt consumption/restore/upload and uncertain connections).
  Transport holds its gate through adapter process and response; crypto and
  direct release hold it through cancellation/background completion.
- An admitted operation may finish; there is no forced cancellation, abort-based
  success, automatic replay, or new provider work once drained. Existing lease,
  one-use approval, provenance and custody rules remain authoritative.
- Lifecycle status is **local evidence only**. Both `provider_pause_safe` and
  `cross_service_ready` are always false. No code here can resume or pause a host
  or decide that a local idle counter is sufficient.
- Exact crypto `POST /admin/lifecycle/pair-readiness` authenticates with its
  lifecycle token and accepts only `{requestId,transportBootId,cryptoBootId}`.
  It verifies its own current boot and excludes draining state, issues a new
  random short-lived challenge to the fixed native private transport host with
  the challenge-only token, exact POST `/admin/lifecycle/peer-proof`, and
  `{requestId,transportBootId,cryptoBootId,proofId,issuedAt}` only. Transport
  verifies its current boot, fresh challenge time, no drain, separate exact
  identity and immutable bounded proof record. Replaying the same fresh exact
  challenge returns the same evidence; mismatch, expired challenge or stale
  proof ID is denied. The crypto rechecks current boot/admission after the
  independently authenticated reply and returns exact no-data proof metadata.
  MAST separately reads transport `GET /admin/lifecycle/pair-proof/<proofId>`
  with the transport lifecycle credential, not the peer token. Proof schemas
  `vault-private-readiness/v1` and `vault-private-readiness-transport/v1` differ
  only by schema; request/boot/proof IDs, canonical checkedAt and true
  authenticated/noData flags must match. Both proof routes reject if their
  current boot is draining or proof is stale (60 seconds). Local cache is
  bounded and reset on restart; no provider, file, GPG, key or custody action,
  no public fallback, no automatic retry, no application admission/open
  mutation follows a probe. A scope failure or cancellation cannot claim
  readiness. Only MAST owns the separate durable cross-service receipt. An outbound session may take
  up to 300 seconds (or longer if a host call is uncertain); wait until actual
  completion, never force a stop.

## Required independent controller and owner UI before activation

1. Owner explicitly requests preparation from the authenticated same-origin Vault
   interface *before* any upload, release challenge, proof consumption or file
   request. No wake by page GET, invalid access, ordinary login or normal HIVE Chat.
2. Dedicated route-less SAGE **control** binding admits only the fixed Vault-pair
   start/status contract into a separate conditional durable mailbox. Never extend
   the existing ciphertext SAGE route or send user credentials/data there. Owner
   attempt identity, exact actor, expiry, service ids and scope are retained and
   checked, with no automatic replay of an ambiguous mutation.
3. Always-on MAST verifies its exclusive provider actor plus the exact configured
   Vault Transport and Vault Crypto identities (no arbitrary ID/URL). It records
   an exact conditional power intent and resumes transport first if actually
   paused, reconciles any uncertain provider result, then verifies independently
   scoped private transport configuration/authentication. Resume crypto only when
   transport is proven reachable. Verify the exact crypto boot/configuration and
   crypto-to-transport no-data authenticated custody probe; do not perform a
   billable provider upload, restore, release or GPG operation merely to wake.
4. When both boot and private identity evidence is current, open admission by
   exact controlled intent and read back each state. A durable external receipt
   must bind owner attempt, both immutable service identities, exact releases/
   instances/boot IDs, authenticated private custody probe, controller actor,
   time and state. UI accepts only the matching receipt and rechecks fresh owner
   session before enabling the existing one-use flow. Uncertain receipt, stale
   boot, rejected identity, changed deployment or unavailable route stays blocked.
5. For future sleep, drain crypto first (seal, inbound and outbound owner lanes),
   then transport only after all active work is settled. Require matching local
   boot-bound drain readbacks, durable custody/claim/release/relay reconciliation
   proving no in-flight or ambiguous remote effects, current provider single-
   instance proof, and exact durable drain/power-intent CAS receipts. No pause
   if any proof is missing or stale. Keep Koyeb management permission out of
   HIVE-UI and the data plane. This foundation intentionally emits no safe-pause
   authorization and does not install a scheduler, connect or activate routes.

Before production, use synthetic files/credentials and isolated provider-state
fixtures; then separately approved real warm/cold and drain/readback acceptance.
Keep all real Vault data, provider spending, keys and production configuration
unchanged until the separate SAGE/MAST receipt protocol, authenticated native
peer-probe path, and explicit owner UI acceptance pass.

## Staged external work custody (default off; not safe-pause authority)

The source contract adds `HIVE_VAULT_WORK_CUSTODY_ENABLED=1` and
`HIVE_VAULT_WORK_CUSTODY_TOKEN`. Both role runtimes must have distinct
dedicated work credentials, distinct from lifecycle/peer/other tokens.
An opted-in malformed selection or missing/duplicate credential stays closed;
the GnuPG bootstrap projects only selected exact lifecycle/peer/work settings,
and checks identity reuse before filtering the original environment. No token
is provisioned. The legacy local `enter` method cannot bypass selected durable
admission.

For each admitted lane, the runtime reserves local accounting under lock before
requesting **one** external durable admission. It sends only fixed opaque
metadata (no plaintext, ciphertext, digests, filenames, object/grant/ticket IDs,
provider identities or keys):

- Fixed trusted TLS POST
  `https://sage.jonathan-harris.online/v1/egress/hive-vault/work-custody/<role>/begin`.
- Exact JSON `{"version":1,"service":"vault-crypto","lane":"seal","bootId":"<32 hex>","epochId":"<32 hex>","workId":"<32 hex>"}`.
  `epochId` is the current controlled local admission intent, not the immutable
  boot ID. Each work ID is freshly generated. Crypto permits only seal,
  owner-inbound and owner-outbound; transport permits only transport.
- Exact 200 no-store JSON receipt with same fields and
  `"ok":true,"state":"admitted"`; bounded body, strict content length/headers,
  no redirect/retry. Do not start provider/data work without that receipt.
- Fixed POST `.../<role>/finish` uses same exact identity plus
  `"terminal":"no_effect"` or `"terminal":"confirmed"`; response has same
  fields and `"ok":true,"state":"finished"`. Only an exact pre-effect denial
  or an independently verified operation result qualifies; never treat generic
  exception, expiry, cancellation or an uncertain response as terminal.

The durable authority must atomically condition begin on an externally
opened role gate with exact boot+epoch and unique work ID, reject duplicates,
and compare-and-set finish on the exact admitted identity and permitted lane.
Each gate's boot, epoch and revision must be immutable per admission. A role
credential cannot open/freeze a gate, read the other role, reconcile historic
items, or authorize pause. Control credentials must remain exclusively at
the external controller. A closed gate prevents new durable admissions
before independent drain proof is read, with no age/TTL exception for an
admitted item. Do not interpret an unknown begin as unsent or retry it, even
if the process has not read any payload. Cancelled requests preserve local
accounting through the asynchronous admission/background task; abandoned
durable rows remain held across replacement boots.

Current source terminal classification:

- Seal: exact durable claim, verified ciphertext storage and restoration,
  GPG verification, attestation if configured, and completed signed response
  are required for confirmed completion. A failure after starting the work
  is held even if the local worker finishes. Before the thread starts, a
  definite invalid body/proof can be recorded as no-effect.
- Transport: before invoking the adapter, a definite body failure is
  no-effect; an exact checked adapter outcome and completed response is
  confirmed. Adapter timeout/error, process-group kill or incomplete
  response after remote work is held, not inferred unsuccessful.
- Owner inbound: before the evidence-processing thread starts, a definite
  request rejection can be no-effect. The evidence/claim may have been
  consumed once the thread starts; a local ASGI send is not a durable
  browser receipt and therefore does not settle the work.
- Owner outbound: admission precedes even the control connection. An idle
  timeout, no frame, connection close, uncertain upload, or exact handoff
  ACK does NOT settle the work. The relay currently has no authenticated
  durable terminal no-work receipt, nor an exact browser/claim outcome
  acknowledgement. A future relay protocol must issue a receipt for the
  exact work+role+boot+epoch/session where no ticket, evidence or grant was
  issued/consumed, or independently reconcile a handed-off or aborted
  ticket/grant with its durable evidence. The authority must authenticate
  and conditionally settle only that exact work identity. Do not invent a
  no-work receipt from timeout or replay a prior owner command.

This HIVE patch alone does not implement the authoritative SAGE/D1 gate and
ledger, controller/Mast CAS, bridge route, role-specific tokens, relay
terminal receipt or reconciliation of historic ingest/export and provenance
claims. Before enabling, prove bootstrap/gate selection in each immutable
role image; provision and test the scoped external ledger; prove no other
role can write/read an unrelated lane; freeze crypto first then transport;
read exact zero outstanding admitted/uncertain work across all relevant
boots and lane-specific ledgers, plus current local drain and provider
release/instance/boot/epoch evidence. Independent exact old claim/relay
settlement is still required. Without the relay's authenticated no-work
terminal evidence, ordinary idle control sessions may remain held and
prevent automated sleep. Keep this feature disabled until that is resolved;
`provider_pause_safe` and public/prod access never change from this source.
