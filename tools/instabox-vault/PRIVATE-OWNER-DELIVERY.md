# Private ciphertext handoff: staged, disabled by default

The existing `crypto-service` Docker target hosts an optional internal-only
handoff. Use only Koyeb **Private** ingress at the pinned
`hive-vault-crypto.hive-vault.internal:8000`, through the isolated broker's
scoped Workers VPC service. Do not configure a public Koyeb route, hostname,
wide VPC network binding, or shared HIVE/chat/file reverse proxy. Prove the
actual tunnel-to-private-mesh hop and denial of public access before enabling.

The broker must authenticate the actual owner, enforce explicit recent
dedicated passkey approval for this exact file, retain the approval proof on
the server, and use a unique one-use delivery record. This path does not
authorize a file using a PR review, filesystem access, a bearer supplied by
a browser, or a chat session. GnuPG file encryption and the separate,
explicit offline detached-approval mode are unchanged. No signing or
decryption key is requested by this delivery endpoint. It has no plaintext
output, public URL, raw storage path, filename or model call.

## Broker contract

The server-only caller issues `POST /v1/owner-ciphertext-release` with the
distinct configured bearer, `Content-Type: application/json`, a single exact
Content-Length, and canonical compact JSON `{"delivery_id":"<32 lowercase
hex>"}` with no query. Do not give this ID or bearer to the browser. The
configured route consumes broker evidence using only `{delivery_id,instance}`.

All cloud lookup endpoints below are **fixed**, distinct HTTPS deployment
origins, each with Cloudflare Access Service Auth and a separate app bearer.
Koyeb cannot directly invoke Cloudflare Workers service bindings. No endpoint
is anonymous; no DNS, Access policy or Worker binding is enabled by this PR.
Set SHA-preserving uncached response handling: canonical compact sorted-key
JSON in ASCII, `200 application/json`, exact Content-Length, and
`Cache-Control: no-store`. A compression/chunked reply, redirect, malformed
record, denial, uncertain result or timeout fails closed without retry.

1. `https://hive-vault-delivery-evidence.jonathan-harris.online/v1/owner-delivery-evidence/consume`.
   Return the following canonical record only after **atomically consuming**
   the exact live owner-approved delivery entry for the requested deployment
   instance. This trusted broker binds all identity fields to dedicated
   passkey verification. None of them is accepted from a browser form, raw
   identity header, or decoded JWS. `manifest_b64` is canonical unpadded
   base64url of the exact original manifest bytes.
   `{delivery_id,manifest_b64,approval_proof,context:{actor,origin,nonce,verified_at},custody:{instance,object_id,sha256,size_bytes}}`
2. `https://hive-vault-provenance.jonathan-harris.online/v1/verified-ciphertext-provenance`.
   The verifier requests only `{instance,object_id}`. This independent
   authority retrieves a **completed, verified** ingestion receipt (not an
   expected-storage reservation and not an echo of the caller's manifest).
   It returns only `{instance,object_id,sha256,size_bytes,status:"verified"}`.
3. The owner export claim endpoint is the existing separately configured
   [durable claim interface](deployment/claim-ledger/EXPORT-CLAIMS.md).
   It is called only after the browser JWS, independent provenance and
   exact restored ciphertext have all been verified. Use its exact native
   route/host, independent approvals and separate D1 store. No local fallback,
   duplicate download, or mode switch.

Ingested ciphertext only (9 MiB maximum) is read back from the pinned private
InstaBox transport; the signed approved manifest, independently verified
receipt and actual ciphertext SHA-256/size must all match. Expiry is checked
before release and again just before sending. This handoff holds encrypted bytes only; separate seal ingress may handle
approved original bytes transiently in RAM. Do not log request or response bodies, OAuth tokens,
approval proofs or signatures, credentials, paths, or file contents.

A valid private `200 application/octet-stream` response carries exact
Content-Length, `X-Vault-Sha256` of those ciphertext bytes and
`X-Vault-Release-State: claim-consumed`. The broker must validate full byte
length and digest before handing back an encrypted attachment with a safe
constant filename; never return a vault path, signer proof, download ID,
provider/storage link or public capability. Preserve no-store behavior.
**Claim consumed, bytes sent upstream and browser receipt are distinct.**
A disconnect or truncated transfer remains consumed, and never authorizes
automatic replay; a new explicit owner approval is needed for another attempt.

## Runtime configuration

The optional route responds 404 until `HIVE_VAULT_PRIVATE_OWNER_DELIVERY_ENABLED=1`
and complete valid configuration are present. It shares the existing
`crypto-service` mux but does not enable cryptographic ingestion, opening files,
or release from HIVE Chat. Configure only after isolated end-to-end validation:

- Existing `HIVE_VAULT_INSTANCE`, exact numeric `HIVE_VAULT_OWNER_ACTOR`,
  `HIVE_VAULT_BROWSER_APPROVAL_{ISSUER,AUDIENCE,ORIGIN,KID,PUBLIC_KEY}` (raw
  Ed25519 public key as 64 hex characters), and dedicated
  `HIVE_VAULT_OWNER_DELIVERY_CALLER_TOKEN`.
- Private transport uses its existing `HIVE_VAULT_TRANSPORT_CALLER_TOKEN`.
  Do not mount its InstaBox credential into the crypto worker.
- `HIVE_VAULT_DELIVERY_EVIDENCE_{HOST,TOKEN,ACCESS_ID,ACCESS_SECRET}` and
  `HIVE_VAULT_VERIFIED_PROVENANCE_{HOST,TOKEN,ACCESS_ID,ACCESS_SECRET}`.
- Existing independent `HIVE_VAULT_EXPORT_CLAIMS_ENABLED`,
  `HIVE_VAULT_EXPORT_CLAIM_HOST`, `HIVE_VAULT_EXPORT_CALLER_TOKEN`, and
  `HIVE_VAULT_EXPORT_ACCESS_CLIENT_{ID,SECRET}`. The handoff projects
  export-role credentials only; the crypto ingress role is distinct.

Synthetic checks exercise the real ASGI entry point with real disposable
Ed25519 signatures, fixture evidence/provenance/ledger and dummy encrypted
bytes. Image tests verify the disabled path is absent without network.
Before activation, separately prove actual passkey owner approval, dedicated
single-use evidence, live verified custody/provenance, D1 durable claim,
tunnel and Access restrictions, and **one genuine approved complete ciphertext
download with matching digest**. Neither an image build nor a claimed receipt
proves this last result.
