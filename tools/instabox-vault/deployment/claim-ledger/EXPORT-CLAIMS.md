# Dedicated durable export claim service (default off)

This operation consumes **one owner-approved attempt**, not a file upload,
download, or public storage link. It never accepts or emits ciphertext content,
a signed permit file, an owner private key, or a user-controlled SQL fragment.
Move no file to an operator or device until the separate authenticated export
boundary accepts a usable receipt and verifies the exact recovered bytes.

## Prerequisites (not provisioned)

1. The isolated Koyeb **export** supervisor authenticates the actual owner
   session, pins the owner's public signing fingerprint, verifies a binary
   detached signature for the exact permit, and binds the permit to trusted
   ciphertext provenance before any claim. It calls the client once. The
   caller is the only workload with the dedicated random role token; the
   transfer worker, HIVE Chat, model services and browsers do not receive it.
   A bearer authenticates the pinned workload, not the human signature;
   the Worker trusts that workload's completed check, never a caller header
   that says an owner approved.
2. Apply the existing migration **only** to a dedicated export metadata D1
   database and bind exactly that database as `VAULT_EXPORT_LEDGER`. No
   Cloudflare API key or unrestricted D1 endpoint goes to any Koyeb service.
   Bind the pinned instance as `VAULT_EXPORT_INSTANCE_ID`. This Worker offers
   only a fixed prepared INSERT and no list/update/delete/admin operation.
   Rollback must not restore older claims while permits could still be valid.
3. The checked-in Wrangler template has `workers_dev: false`,
   `preview_urls: false`, no routes or bindings, and the handler disabled.
   If Koyeb-to-Cloudflare needs a dedicated HTTPS hostname, that hostname is
   **unprovisioned** and conditional on verified service-only ingress. Set up
   exact [Cloudflare Access Service Auth](https://developers.cloudflare.com/cloudflare-one/access-controls/service-credentials/service-tokens/)
   restricted to the **distinct export caller's service token**, with no
   Bypass, broad Allow, public origin, default hostname, or alternate route.
   Pin the exact lower-case hostname in both components. Keep workers.dev
   and version/preview URLs disabled; verify this independently after release.
   Do not turn the handler on if edge or alternate-host denial is unknown.
4. Provision the app bearer as a secret on the Worker through
   `VAULT_EXPORT_CALLER_TOKEN`; never put it in a Wrangler file or repo. It
   must be distinct from both Access credentials. Pin the exact host as
   `VAULT_EXPORT_CLAIM_HOST` and only enable `VAULT_EXPORT_CLAIMS_ENABLED=1`
   after the above controls are separately verified. The fixed handler
   performs a timing-safe app bearer comparison in addition to edge policy.
   Do not enable request-body, secret, or receipt logging. Access may record
   policy decisions and traffic metadata; this code emits no application logs.
5. Pin the export caller's existing `HIVE_VAULT_ROLE=export` and
   `HIVE_VAULT_INSTANCE`, plus `HIVE_VAULT_EXPORT_CLAIM_HOST`,
   `HIVE_VAULT_EXPORT_CALLER_TOKEN`, `HIVE_VAULT_EXPORT_ACCESS_CLIENT_ID` and
   `HIVE_VAULT_EXPORT_ACCESS_CLIENT_SECRET`. Set
   `HIVE_VAULT_EXPORT_CLAIMS_ENABLED=1` only after the exact trusted route is
   ready and after the export supervisor has passed isolated acceptance.
   Never set these in transport or pass them through request objects.

## Protocol and failure handling

`claim_client.claim_verified(permit)` receives the strict parsed existing v1
export permit only after the independent owner signature and ciphertext checks.
It sends a canonical JSON metadata projection over direct TLS, once, and rejects
all redirects, unexpected response metadata or ambiguous outcomes. In the
protected Worker, `POST /v1/export-claims` accepts exactly these sorted keys:
`expires_at,grant,instance,issued_at,object_id,sha256,size_bytes`. JSON is ASCII
with no optional whitespace, duplicate keys or trailing bytes. The file and the
permit signature never travel. Only an authenticated 201 containing exactly
`claimed_at,grant,instance,object_id,sha256,size_bytes` may be used. The Worker
uses the [D1 prepared statement binding](https://developers.cloudflare.com/d1/worker-api/prepared-statements/)
and database clock; no worker clock can keep an expired grant valid.

A denial, transport error, timeout, malformed/ambiguous result or crash is not
permission. Do not retry the same grant; it may already be consumed. Do not
fall back to a local `used/` receipt. Reconcile within the trusted workflow
and require a fresh exact owner approval before attempting a separate claim.
Receipt success is not delivery. Independently verify restored bytes, and
check the signed expiry immediately before the authenticated delivery step.
Do not issue a reusable raw object URL.

## Offline checks and required live evidence

From the root of the repo run
`node --test tools/instabox-vault/deployment/claim-ledger/test_worker.mjs`.
From `tools/instabox-vault` run `python3 -B -m unittest -v test_claim_client`.
The Worker fixture delegates the exact static binding query to a disposable
file-backed SQLite database. The client fixture simulates TLS network methods.
Neither test provisions a Workers route, verifies live D1 semantics or edge
policy, authenticates the owner on Koyeb, or proves a real download.

Before accepting live service, verify the exact approved hostname and identity
with two staged disposable workloads: the approved Koyeb export caller and
an unrelated/transfer caller. Prove Access denial without its exact service
token and Worker denial with that edge token but without the pinned export
bearer; verify inactive workers.dev and version previews. Then test one actual
owner-approved dummy permit, a concurrent duplicate, restart/replay, expiry,
a wrong-file restore and a bounded owner-only delivery. Leave activation off
if any of those remain unverified.
