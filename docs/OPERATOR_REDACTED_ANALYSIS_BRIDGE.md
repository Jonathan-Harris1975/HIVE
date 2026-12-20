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
`hive-paid-authority-permit/v1` and detached Ed25519 signature. Its validity is
at most one hour and it is tied to the exact release pair, dedicated
workspace/inference key identity, R2 account/writer, one UTC monthly grant and
an audited operation allowance. Record the real evidence for the attested
controls, including network identity, sole writer, exclusion from restores,
no auto-top-up or overrides, and the enforceable storage operation ceiling.
An in-process counter is defence in depth, not evidence of an external cap
across restarts or instances. Do not issue a permit when a control cannot be
independently proved or reuse a permit after a change to the deployed scope.

The issuer checks the current workspace logging controls, sole active key and
monthly limit, exact ZDR allow-list and assignment, and the dedicated private
R2 bucket and indefinite lock directly using read-only credentials. Absent,
unrecognized, unreachable and changed states refuse the lease. The issuer
signs a challenge-bound compact response using a key distinct from the
operator approval key. Install only the signer public key on AIMS and keep
management secrets only in the authority's approved secret storage. Do not
enable any paid flag, publish an authority endpoint or dispatch test inference
until the exact private mesh/port, authenticated scope and budget proof are
verified from the live deployment.

### Durable paid-attempt admission (before activation)

The authority requires a separate, persistent filesystem mounted at
`/var/lib/hive-paid-attempts`. The process verifies the exact Linux mount,
not an ancestor or an ordinary container directory. Do not add a volume until
its cost, Frankfurt support, scaling behaviour and restore isolation have
been confirmed. This is in addition to (not a substitute for) the independent
R2 storage-operation allowance and the immutable reservation/settlement ledger.

During a controlled activation, provision the private mount and a single
private directory named with the approved R2 epoch, both owned by the authority
process with permissions 0700. Provision a mode 0600 `grant.json` inside that
directory as a compact JSON object with fields in this exact order:
`account`, `bucket`, `epoch`, `slotCount`, `opensAtMs`, `closesAtMs`,
`maxPaidAttemptLeases`, followed by a single newline. The values must match
the signed permit. Never mount or restore an older copy for an existing grant,
or remove/recreate its epoch directory. The runtime cannot bootstrap one.

Every custody attestation needs an exclusive attempt directory and a synced
parent directory before signing. A failed or ambiguous claim never refunds a
slot. Verify in isolated storage that restarting the signer does not reopen an
exhausted grant. If the mounted volume disappears, is rolled back, or has an
uncertain origin, keep paid mode off and revoke the grant. This mount does not
make the existing mesh IP pins stable and is not a live activation receipt.
