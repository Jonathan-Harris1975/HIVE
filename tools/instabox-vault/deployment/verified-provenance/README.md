# Independent verified ciphertext provenance (off/unbound)

Worker template name: `hive-vault-verified-provenance`. Use a **dedicated**
EU-jurisdiction D1 database after reviewed adoption. Do not read, reuse or
bind the ingestion-claim or export-grant databases. No database ID, DNS,
routes, secret, or binding belongs in the checked-in template.

An ingestion claim begins **before** provider I/O. It is not verified storage.
This separate record is admitted only after the isolated crypto runtime has
matched actual InstaBox ciphertext byte-for-byte and passed GnuPG integrity
verification by discarding the decrypted stream. The runtime keeps its
existing producer response HMAC. When optional attestation is explicitly
enabled, it adds a purpose-specific compact Ed25519 provenance attestation
in `X-Vault-Provenance-Proof`. The registered producer verifies the original
v1 HMAC and exact successful response before handing its attestation to the
private writer. The `producer-binding.mjs` completion adapter is for an
isolated, enrolled Cloudflare Worker producer only: it verifies the original
HMAC and exact descriptor, forwards only the signed attestation over the
fixed `VAULT_PRODUCER_PROVENANCE_WRITER` service binding, and separately
matches the durable 201 response. Use it only after the producer receives
its genuine authenticated crypto response. No producer/ingress is created
or enabled by this file. If the writer already committed but the reply was
lost or a duplicate is returned, the caller sees an unconfirmed result;
it never retries or switches storage routes. An absent/invalid attestation,
mismatching ciphertext or uncertain result is not success.

## Separate read/write identities

- **Write only with an enrolled producer and separately reviewed private
  service binding:** `POST https://hive-vault-provenance-writer.internal/v1/record-verified-ciphertext`,
  canonical body `{attestation}`, exact independent writer bearer. This is
  a binding-only address, never a public DNS hostname. The Worker rejects
  writes to the read hostname. No registered producer or private write
  binding is provisioned by this change. The optional completion helper uses
  the producer-only `VAULT_PRODUCER_PROVENANCE_ENABLED=1`,
  `VAULT_PRODUCER_INSTANCE`, `VAULT_PRODUCER_RESPONSE_HMAC_HEX`, and
  `VAULT_PRODUCER_PROVENANCE_WRITER_TOKEN`. Never introduce a public hostname
  for writes or grant the shared Chat/transport runtime these values.
- **Read only via the approved Access Service Auth provenance host:**
  `POST https://hive-vault-provenance.jonathan-harris.online/v1/verified-ciphertext-provenance`,
  canonical `{instance,object_id}`, distinct reader bearer and verified
  scoped Access identity outside this Worker. Return only canonical
  `{instance,object_id,sha256,size_bytes,status:"verified"}` with no-store.
  No writer credential in the release runtime. No override or fallback.
- Apply `0001_verified_provenance.sql` only after protected acceptance.
  The D1 clock and primary key enforce short-lived proof and append-only
  durable identity. Expiry governs insertion, not later read of already
  verified provenance. A duplicate fails, never overwrites or sends a
  second provider action. Keep database access audited and route-scoped.
  Do not store attestation, HMAC, input hash, raw file/path, owner evidence
  or ciphertext in D1. Neither this record nor its attestation approves an
  export; the separate owner grant is still mandatory.

## Private review producer read (off/unbound)

The authoritative Worker build entry is `entrypoint.mjs`; it imports
`worker.mjs` and preserves that module's default external/writer dispatch.
After protected review, bind only `hive-vault-entry-producer`'s
`VAULT_PRODUCER_VERIFIED_CUSTODY` to this Worker's named
`VaultVerifiedProvenanceRead` entrypoint, never the default entrypoint.
Keep `VAULT_PROVENANCE_PRIVATE_READER_ENABLED=0` until the exact deployed
binding is confirmed. Both the master and private-reader flags must be `1`
and the existing instance pin and D1 binding must be valid. Neither HIVE-UI's
shared gateway, the transport service, nor ordinary HTTP gets this binding.

The private reader accepts only `POST
https://vault-provenance.internal/v1/verified-ciphertext-provenance` and the
exact canonical JSON body `{instance,object_id}`. It uses the existing
pinned-instance SELECT and returns only the same five verified metadata
fields. It rejects browser or runtime-auth headers; the named Cloudflare
binding is this role's capability, not a request-supplied identity. Do not
publish this hostname, configure a route, or share the external runtime's
reader/writer credentials. The default entrypoint still rejects this origin.

A repeated authorized metadata lookup is deliberately read-only and idempotent.
It cannot authorize, reissue, consume or replay an export. Review intent,
one-use owner approval and the independent export claim remain separate.
Before activation verify the real producer holds the only inbound binding to
this named entrypoint, and exercise a separate synthetic verified custody
object and the default-route negative case.

## Crypto signer custody

Keep `HIVE_VAULT_PROVENANCE_ATTESTATION_ENABLED` off until accepted. The signer
requires a separately provisioned `HIVE_VAULT_PROVENANCE_KEY_ID` and
`HIVE_VAULT_PROVENANCE_PUBLIC_KEY` (64 hex characters). That public key is also
pinned in the verifier—only the public key. Choose either the separately reviewed external supervisor mount at
`/dev/shm/hive-vault-provenance/signer.pkcs8.der` with the bootstrap flag off,
or the explicit isolated bootstrap hand-off in
[CRYPTO-BOOTSTRAP.md](../../CRYPTO-BOOTSTRAP.md). Both require the raw DER
to derive the exact public pin. The bootstrap path reads only its own
fresh verified tmpfs directory, never falls back to a prior mount, and
removes the injected secret from the serving environment via exec.
No automatic key generation, persistent key file, or reuse of
GnuPG/owner signing materials is supported.

Out-of-band snapshot/swap/core-dump and host-admin exposure controls still
matter on managed compute. No service should claim a permanent key can be
protected from administrators of the running host. This never goes into
HIVE Chat, InstaBox, the owner approval issuer or transport.

## Acceptance

Tests below operate only on synthetic files/keys/database bindings. They do
not prove an enrolled producer, secure key mount, Access policies, existing
provenance, production cloud storage, or a successful export.

```sh
python3 -B test_provenance_attestation.py
node --test deployment/verified-provenance/test_worker.mjs
```

## Registered private seal producer candidate

See [the route-less private producer](README.private-producer.md) for the
separately enrolled, disabled operator-only implementation, fixed private
crypto request and terminal job reservation. No deployment, caller authority,
secret, input route, provider write or live acceptance is provisioned by source.
