# HIVE operator-only redacted analysis bridge

This is an inactive HIVE server route for general/operator use only. It does not
enable the restricted workspace, change normal chat, shorten authentication,
change a production publishing/model route, add MFA, or configure any upstream.
It accepts explicitly acknowledged redacted text only, not files, raw private
material, credentials or URLs. Detection is a backstop, not a redaction tool.

The existing HIVE admin bearer authenticates the gateway only. It is never
forwarded as authority for AIMS. HIVE forwards only the exact supported JSON and
only to the fixed AIMS private listener at
`http://aims.zeroth-kara.internal:18768`. It uses no public alias, ambient
proxy, redirect, fallback, or retry. Requests and responses are bounded; no
input/output content is written or reflected in application logs or telemetry.

## Activation gate (do not set any of these just by merging)

1. Verify with infrastructure evidence that HIVE and AIMS share the encrypted
   Koyeb mesh and actual region, that the AIMS private listener binds only as
   intended, and that its dedicated port cannot be addressed via any public
   route. HTTP is for the encrypted mesh only, not the public internet.
2. Complete AIMS's independent origin-ingress and no-cost/no-retention release
   gates. Create a fresh unrelated scoped token (at least 32 bytes random,
   URL-safe), separate from the HIVE admin, suite, other service and provider
   bearers, in server-only secret storage. Set only the dedicated
   `HIVE_REDACTED_ANALYSIS_SERVICE_TOKEN`; do not use or copy a broad bearer.
3. Verify the dedicated authenticated HIVE-UI handler on the existing HIVE
   gateway for these exact paths. It must deny encoded aliases and avoid the
   generic proxy, fallback origins, and browser credentials or metadata. Do
   not substitute normal HIVE chat or a public AIMS upstream.
4. Only after those checks, set both
   `HIVE_REDACTED_ANALYSIS_PRIVATE_MESH_VERIFIED` and
   `HIVE_REDACTED_ANALYSIS_ENABLED` in HIVE's production runtime. Neither is
   set by this change, and local and test environments never contact AIMS.
   Disable either flag and revoke the scoped credential to roll back.

The synthetic tests enter the actual HIVE HTTP routes and replace transport
in-process. They establish the HIVE-side contract and safety controls, not live
network reachability, access policy, public isolation or provider permission.

## Optional paid ZDR relay

`POST /v1/system/redacted-analysis/paid/analyse` requires the existing operator
admin boundary, explicit `mode: "paid_zdr"`, and a separate server-held
credential scoped to the fixed AIMS `/ops/redacted-analysis/paid/analyse` route.
It does not use the ordinary or free relay and never retries. The separate paid
switch defaults off. `HIVE_REDACTED_ANALYSIS_PAID_MESH_VERIFIED` must remain off
until the dedicated port and both exact running releases are independently
verified. The AIMS origin, not HIVE, must enforce the independently verified
OpenRouter workspace, immutable allowance, and provider settlement. This
change does not create a UI choice, activate the feature or reroute production.

## Independent paid-analysis authority

The HIVE authority runs as a separately configured Node child with only scoped
credentials, on the verified Frankfurt mesh bind at port 18769 (Public off, no
routes or domain). It does not mount on the main HIVE app, does not send input
to providers, and it holds no inference or R2 data-writer credential. The
AIMS runtime calls only its private lease path with a scoped relay secret and a
fresh nonce. Neither startup nor a lease request invokes a model.

Production requires a separate operator-signed compact JSON
`hive-paid-authority-permit/v2` and detached Ed25519 signature. Its validity is
at most one hour and it is tied to the exact release pair, dedicated
workspace/inference key identity, R2 account/writer, one UTC monthly grant and
an audited operation allowance. Record the real evidence for the attested
controls, including network identity, sole writer, exclusion from restores,
no auto-top-up or overrides, and the enforceable storage operation ceiling.
An in-process counter is defence in depth, not evidence of an external cap
across restarts or instances. Do not issue a permit when a control cannot be
independently proved or reuse a permit after a change to the deployed scope.

The issuer checks current workspace logging controls, the sole active key and
monthly limit, both exact named model-availability and budget policies, and the
dedicated private R2 bucket and indefinite lock directly using read-only credentials.
The v2 permit binds both the model policy ID (`guardrailId`) and budget policy ID
(`budgetGuardrailId`) and the provider key hash must match the inference-key SHA-256
in its binding. Legacy v1 permits are refused. Use the exact scoped policy detail GETs
documented by OpenRouter:
`/api/v1/guardrails/policies/model-availability/{id}?workspace_id={workspaceId}`
and `/api/v1/guardrails/policies/budget/{id}?workspace_id={workspaceId}`.
Neither the potentially mutating assignment-lookup GET nor policy writes are used.
The Personal Custom management credential must have Read Only for API keys, Guardrails,
and Workspaces, and None for every other resource. Personal credentials are not workspace-scoped;
only the exact approved workspace and named policies are requested by this authority.
In particular, do not repurpose the shared account-wide read/write cost-monitor key.

An explicit `node scripts/paid_policy_preflight.mjs` diagnostic in the secured HIVE
runtime can independently check the provider policies without a permit, only with
`HIVE_PAID_AUTHORITY_OPENROUTER_READ_KEY`, `HIVE_PAID_AUTHORITY_WORKSPACE_ID`,
`HIVE_PAID_AUTHORITY_PROVIDER_KEY_HASH`, `HIVE_PAID_AUTHORITY_MODEL_POLICY_ID`,
and `HIVE_PAID_AUTHORITY_BUDGET_POLICY_ID` from independently approved inventory.
Its output is a fixed boolean and never an authorization or lease. The runtime
must still verify the actual v2 signed permit, private mesh and custody at every lease. Absent,
unrecognized, unreachable and changed states refuse the lease. The issuer
signs a challenge-bound compact response using a key distinct from the
operator approval key. Install only the signer public key on AIMS and keep
management secrets only in the authority's approved secret storage. Do not
enable any paid flag, publish an authority endpoint or dispatch test inference
until the exact private mesh/port, authenticated scope and budget proof are
verified from the live deployment. The signed permit’s HIVE deployment field
must match the platform-provided `KOYEB_REGIONAL_DEPLOYMENT_ID`, not a service
ID or the top-level deployment shown in the dashboard. A same-commit
redeployment with a different regional ID invalidates the prior permit.

### Persistent paid-attempt counter (Cloudflare)

The independent authority must claim a slot from the dedicated SQLite-backed
`hive-paid-attempt-custody` Durable Object before it signs a custody lease.
It performs a separate no-mutation check for release leases. An exhausted,
missing, expired, unverified or unreachable counter never falls back to
in-memory approval. R2 still owns the immutable reservation and settlement.
Only fixed grant metadata and the one-time authority challenge reach the
counter: no prompts, answers, inference credentials or raw receipts.

1. Verify the current Cloudflare plan and available included usage for Workers,
   SQLite Durable Objects and R2. Do not change account-wide spend settings.
   Deploy only the isolated Worker, with both flags false, no public route,
   no workers.dev or preview access and no log or trace sinks.
2. Before attaching the exact custom domain, require a Cloudflare Access
   service-auth policy for it, with no bypass, wildcard or public allowance.
   The Worker additionally authenticates its distinct call bearer and exact
   hostname. Keep the short-lived enrollment bearer and Access principal
   separate from HIVE's caller credentials. Verify unsigned/deauthorized traffic
   is denied by Access before it reaches the Worker; never add a public fallback.
3. Retain the independently verified DO namespace identity across versions.
   Never recreate the binding, restore older counter data, or enroll a
   replacement for a month whose admission history is uncertain. If continuity
   cannot be guaranteed, disable the counter and do not sign another grant.
4. Under operator change control, temporarily enable enrollment, supply the
   exact approved grant and cap once, and disable enrollment and revoke the
   enrollment credentials. One UTC month admits at most one grant; test with
   a separate namespace so a synthetic run cannot consume a production grant.
   Keep the short signed operator permit, exact releases, immutable R2 lock,
   restricted writer and storage allowance requirements in force.
5. Bind only the dedicated call/Access credentials in HIVE's secret store.
   Exercise missing and exhausted claims, concurrency, runtime replacement,
   enrollment disabled and the rollback off switch without any model requests.
   Launch requires separate provider policy and private HIVE–AIMS acceptance.

## Dedicated Cloudflare Workers Free alternative

An explicitly selected, independent Workers Free account can serve the same
operator-only reviewed-text contract directly from HIVE. With
`HIVE_SECURE_CF_ENABLED=true`, neither the old free relay nor the paid relay
is available. Normal HIVE chat and every production route remain unchanged.

Before release, independently verify Workers Free is active, no payment method
is on file, the account is distinct from every existing Cloudflare production
account, and the key has only Workers AI Read and Edit on that one account.
Store the token solely as a Koyeb secret; bind only the HIVE runtime. Configure
`HIVE_SECURE_CF_ACCOUNT_ID`, `HIVE_SECURE_CF_API_TOKEN` and
`HIVE_SECURE_CF_FREE_VERIFIED=true` only after these checks. The latter is a
deployment assertion, not a live billing proof; do not upgrade the account or add
a payment method. A scoped model-catalog read is required on readiness and
before inference. There is no provider fallback, gateway, cache, persistent
prompt or tool access. Cloudflare's Free account enforces the daily allowance;
a local counter cannot replace this guarantee. The one reviewed excerpt is
preserved exactly rather than compressed, since no safe older chat history is
in this request. Unredacted files and credentials remain prohibited.

Verify actual owner-authenticated HIVE-UI readiness and one harmless synthetic
reviewed excerpt, unauthenticated and secret-like rejection, exact provider
identity, and no billable usage before declaring it live. Roll back by setting
`HIVE_SECURE_CF_ENABLED=false` while keeping both OpenRouter bridge flags off.
References: https://developers.cloudflare.com/workers-ai/platform/pricing/,
https://developers.cloudflare.com/workers-ai/platform/data-usage/,
https://developers.cloudflare.com/workers-ai/configuration/open-ai-compatibility/.
