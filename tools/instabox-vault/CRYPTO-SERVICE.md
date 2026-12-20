# Private crypto ingress: staged, not enabled

Koyeb's `crypto-service` Docker target runs one non-root ASGI process on
internal TCP 8000. Use a Koyeb **Private** service (never add a public route,
domain, or HIVE Chat handler). `crypto` remains the existing one-shot command
image. `transport` separately holds only ciphertext and its narrowly scoped
InstaBox credential. Do not mount any GnuPG keyring into transport or load
`owner_release.py` as an HTTP handler. The running crypto process can see
plaintext; host custody, private networking, no snapshots of decrypted memory,
keyring isolation and a no-core-dump/no-unencrypted-swap baseline are must-pass
production checks. An always-on physical workstation is not assumed.

## Registered producer only

Set `HIVE_VAULT_CRYPTO_SERVICE_ENABLED=1` only after the approved rollout gates.
The service rejects startup configuration missing any of these required inputs:

- Operator instance ID, `HIVE_VAULT_INSTANCE` (32 lowercase hex characters),
  and one fixed producer identifier, `HIVE_VAULT_CRYPTO_PRODUCER`.
- `HIVE_VAULT_CRYPTO_CALLER_TOKEN`, `HIVE_VAULT_CRYPTO_REQUEST_HMAC` and
  `HIVE_VAULT_CRYPTO_RESPONSE_HMAC`: independently issued producer credentials;
  HMAC keys are 32 bytes encoded as 64 lowercase hex characters. These secrets
  belong only to this service and the approved non-browser producer. Never
  use a browser, agent chat, shared GitHub secret or user-controlled header to
  supply identity. The fixed producer constructs and verifies proofs locally.
- Fixed private `HIVE_VAULT_ENCRYPTION_KEYRING` and
  `HIVE_VAULT_DECRYPTION_KEYRING` directories, separate and owned by the process
  at mode 0700, and the full exact `HIVE_VAULT_ENCRYPTION_FINGERPRINT`.
  Provision only approved key material via trusted custody and never place
  the encryption/decryption private key or owner signing key in an image.
  The service takes no recipient/file-name/key-path parameters from the caller.
- `HIVE_VAULT_TRANSPORT_CALLER_TOKEN` is scoped only to the documented
  custody service `hive-vault-transport.hive-vault.internal:8000`.
- `HIVE_VAULT_INGESTION_CLAIM_HOST`, `HIVE_VAULT_INGESTION_CLAIM_TOKEN`,
  `HIVE_VAULT_INGESTION_CF_ACCESS_ID` and
  `HIVE_VAULT_INGESTION_CF_ACCESS_SECRET`. Use a separately approved,
  fixed-origin HTTPS Service Auth endpoint. Do not reuse the export-claim
  host, token, database binding or Access identity. There is no local
  fallback, automatic retry, provider transfer when claiming fails, or
  fallback to public network routes.

Send only an approved fixed source via `POST /v1/seal-and-store` with no query.
Use binary content, an exact decimal Content-Length between 1 byte and 8 MiB,
and one each of the pinned bearer `Authorization`, `X-Vault-Producer`,
`X-Vault-Job-ID` (unique random 32 lowercase hex), `X-Vault-Issued-At` (UTC
epoch seconds), and `X-Vault-Proof`. At most one request is in flight per
process, and its exact approved byte stream stays in memory. Do not reuse a
job ID if a result is uncertain. This service has no plaintext readback,
user-facing download, listing, model call, path selection or export route.

For wire proofs, use HMAC-SHA256 and lowercase hex. Request input is
`hive-vault/private-seal/request/v1\n` plus sorted compact ASCII JSON of
`{instance,producer,job_id,issued_at,size_bytes}`, followed by newline and
the body SHA-256 in lowercase hex. Response input is
`hive-vault/private-seal/response/v1\n` plus job ID, newline, request proof,
newline and the exact JSON receipt bytes. A successful HTTP 201 carries the
response proof in `X-Vault-Receipt-Proof`. The fixed producer verifies the
response HMAC and receipt identity, type, and scope before accepting it. An
unsigned error or lost connection is not evidence of no side effects.

## Durable ingestion and re-read

The crypto process seals in RAM and consumes a durable ingestion claim that
binds the new ciphertext SHA-256 and size (object ID is the unique job ID).
Only then can the fixed mesh transport write to InstaBox. It must read the
same object back, match exact bytes, and pass GnuPG integrity/decryption
verification with plaintext discarded. The response contains only ciphertext
metadata; raw bytes and input fingerprints never appear in logs or in D1.

[The separate ingestion Worker and SQL](deployment/ingestion-ledger/) form a
metadata-only claim endpoint, default off, with no configured route, D1 binding
or credential. Deployment must independently bind the dedicated D1 database,
verify its exact schema/triggers and Access service-auth boundary, and prove
a single append-only claim under concurrency. A claim records expected
ciphertext provenance, **not** successful custody; the registered producer
must retain the verified signed success receipt in a protected metadata
record. An uncertain provider write must be reconciled against that claim,
not replayed or marked verified. A trusted reconciliation path has not been
activated.

## Owner release is separate

`owner_release.py` is not registered as a route by either Koyeb service.
A future owner edge must supply an independently authenticated owner identity
and a binary signed exact-file permit. It must read protected provenance from
a previously verified ingestion receipt. A bare claim or a permit copying its
own descriptor is not enough. Only after signature, provenance and exact
readback checks may the distinct [export ledger](deployment/claim-ledger/EXPORT-CLAIMS.md)
consume the owner grant. Only the exact encrypted file may be handed back.
Do not enable any browser download, service-wide approval, plaintext export,
or local-ledger replay fallback.

`/readyz` reports configuration presence on the private mesh, not successful
provider use. Before launch, prove both Koyeb services are unreachable
publicly, the producer and both broker identities are registered, and run one
known dummy seal/store/restore/verify plus its independently approved one-use
download. Keep outputs in the ecosystem until genuinely approved.
