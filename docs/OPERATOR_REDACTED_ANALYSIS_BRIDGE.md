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
