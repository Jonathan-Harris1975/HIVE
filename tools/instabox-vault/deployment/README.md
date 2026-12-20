# Koyeb deployment package: not live

These two images are separate from the existing HIVE web deployment.
Use work directory `tools/instabox-vault`, Dockerfile `Dockerfile`, with each
target set explicitly. Build Linux amd64 only. Do not publish an image with
keys, phases enabled, Koyeb/InstaBox credentials or any source material.
Runtime processes are UID/GID 10001 and intentionally default off.

| Target | Configuration and release gate |
| --- | --- |
| `transport` | Koyeb **Private** service, internal TCP 8000, in the same region and organization as the crypto operator service. No public route/domain. Do not assume the Worker service type accepts inbound requests: Koyeb's [Services docs](https://www.koyeb.com/docs/reference/services) describe Workers as not exposed, including on the private network. Use a private Web Service for this ASGI component, and verify exact service-to-service reachability and that no public address serves it. Follow [the transport instructions](../TRANSPORT-SERVICE.md). |
| `crypto` | Command image for an isolated runner, **not** a finished long-running Koyeb Worker. Ship no public route. It exits rather than waiting without a job. The authenticated ingress/scheduler, volatile input handoff, safe live consumption of the D1 receipt, and delivery process must be wired before turning it on. Do not deploy an idle placeholder to get a green label. |

The Koyeb Git builder supports [a target and work directory](https://www.koyeb.com/docs/build-and-deploy/deploy-with-git#dockerfile-settings). Stick to the currently
approved instance, region and scaling constraints; the repo does not select or
change billing. Use only the expected Git revision. Neither target serves
HIVE Chat or holds any production model key. The existing `.age` archive is
outside this package.

## Durable per-export claim (implementation contract)

A local file in `used/` is appropriate only for the existing one-shot, private
single-operator exercise. Do not use Koyeb's ephemeral filesystem for production
replay prevention. The SQL here is an independently testable contract for
a dedicated D1 database; no migration or live binding is applied by this PR.

1. Authenticate the export request and independently verify the owner's
   **binary detached** approval signature against the pinned public key.
   Bind it to the expected deployment, exact ciphertext ID, digest and size,
   fixed action and intended owner delivery. A HIVE/GitHub PR approval alone
   confers no file-export authority. No owner private key is ever ingested.
2. Reach the ledger only through an authenticated dedicated service with a
   D1 binding and one operation: execute the fixed prepared claim query.
   Neither transport worker nor callers receive unrestricted Cloudflare/D1
   API credentials. Never accept user-supplied SQL, arbitrary identity claims,
   or the full signed permit in D1. Configure the service authentication
   and bind the deployment ID out of band.
3. After independently reconciling the ciphertext against protected provenance,
   bind the query values, in order: instance, grant, object, SHA-256, byte size,
   issued UTC seconds and expiry UTC seconds. Device clocks do not control
   claim freshness. Exactly one returned row with the matching first five
   values is permission to attempt staging once. Check it, including timing,
   before staging. Empty, conflicting, expired, transport-failed, or ambiguous
   outcomes must deny, never fall back to a local receipt. A timed-out claim
   may have committed; require a fresh approved grant rather than retrying it.
4. No update/delete/list service operations. Preserve the once-only receipts
   through redeploys, crashes, and restore; never restore an older ledger
   while its permits could still be valid. Do not attempt an export until the
   ledger and the authenticated owner delivery path are verified. Delivery
   returns only the approved ciphertext, not plaintext or a public link.

The SQL uses SQLite-compatible [D1 prepared statements and RETURNING](https://developers.cloudflare.com/d1/sql-api/sql-statements/).
Run `python3 -B deployment/test_claim_ledger.py` from this package to check its
database semantics in SQLite. This does not verify cloud binding, identity,
concurrency across Koyeb instances, or delivery. A live controlled D1 test and
owner-approved dummy export round trip are separate go-live gates.

## Release evidence that is still required

- Cryptographic runner: stable supported key custody, no plaintext logs or
  persistent plaintext volume, an authenticated event producer, isolated
  transient ingress with bounded time/size, file provenance, and a crash-safe
  workflow receipt. At-rest encryption doesn't protect a private key or
  plaintext from a compromised running process.
- Transport: dedicated ciphertext-only InstaBox workspace and approved scoped
  credentials, provider CLI version/checksum and known machine ID, explicit
  private network with no public route, successful real approved dummy
  store/restore byte match, and denied unauthorized reachability.
- Approval path: enrolled owner public certificate; no signing key in either
  image. The claim service must be live, fail closed and pass double-use,
  invalid/expired and wrong-file tests. Approve and deliver exactly one known
  ciphertext via an owner-authenticated terminal or equivalent that never
  grants a reusable raw storage link.
- Connect all steps and retain production-shaped proof before marking this
  automated workflow live. Local tests and a successful image build do not
  satisfy these gates.
