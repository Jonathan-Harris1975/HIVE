# Private seal producer (off, unbound externally)

An isolated Cloudflare Worker is the registered non-browser producer for the
existing private Koyeb crypto role. The default fetch entry point always denies.
The only permitted named service binding is `VaultPrivateSealProducer`; grant
that binding solely to a separately reviewed operator input service, not Chat,
shared HIVE gateway, general proxy, external origin or transport. No public
hostname, workers.dev or preview URL is allowed. Do not enable either flag
until deployment, existing cost allowance, private transport, exact identity,
work admission and source-authorization controls have been verified.

An independently enrolled source authorizer signs a compact canonical Ed25519
`hive-vault-source-authorization+jwt` permit for the exact immutable job ID,
source SHA-256, size, producer and instance, issuer `hive-vault-owner-source-authorizer`,
audience `hive-vault-private-seal-producer`, purpose `seal-approved-source`, and
a 90-second lifetime (`iat`, `exp=iat+90`). The producer holds only the
separate `VAULT_SOURCE_AUTHORIZATION_KID` and `VAULT_SOURCE_AUTHORIZATION_PUBLIC_KEY`
public pin; the source-authorization signer must never be held by the input
bearer holder, producer, crypto provenance signer, shared Chat or transport.
An input bearer and caller-supplied digest alone never authorize anything. The named entrypoint verifies the complete signed permit before selecting any per-job Durable Object; the object independently rechecks it.
Authorization for one job is not reusable for another job ID. Before calling, the input role must prove exact approved source
identity and the existing guarded pair wake/readiness receipt. Input bearer
and named binding are both required. `POST` only to
`https://hive-vault-producer.internal/v1/seal-approved-source`; binary 1 byte to
8 MiB, Content-Length, X-Vault-Approved-Job-ID,
X-Vault-Approved-Source-SHA256 and X-Vault-Source-Authorization. No cookie, Origin, Access assertion or encoding.
The caller must never create a substitute job ID after an uncertain dispatch.

The producer verifies the independent signature and expiry before reading the
source, checks the exact bytes and expiry again, generates the crypto request
HMAC, and
burns a single job-specific SQLite reservation before its first remote action.
The sole provider request is a private VPC Service binding to the existing
`hive-vault-crypto.hive-vault.internal:8000` `/v1/seal-and-store` endpoint.
No global fetch, alternate origin or retry. The existing crypto admission fence
and independent ingestion ledger remain mandatory. The producer accepts only
an exact authenticated successful crypto response; the existing completion
adapter independently checks the response receipt and the existing writer
independently verifies Ed25519 and the append-only D1 insert. The only success
returned is verified ciphertext metadata. The source is not persisted by the
producer and the owned buffer is cleared best-effort; managed-host memory
custody remains a separate prerequisite. No file download or decryption route. The signed permit is never persisted.
The SQLite reservation holds only opaque job ID and held/verified state; never
store input SHA, file, attestation, HMAC, raw credential or path. A readback,
reconciliation or retry authority is NOT provided by this worker. Operator
reconciliation must use existing independent custody evidence, not resend I/O.

Credentials: separate producer input bearer, crypto caller bearer, request
HMAC, response HMAC and writer bearer. They must be different; grant only to
the corresponding enrolled service identities. Producer ID and instance must
match the current exact crypto enrollment, and the independent Ed25519 public
pin must match the separately held private signer. Keep the signer out of the
producer; the dedicated writer validates its signature. Both master flags
are off in the template. Provision the exact private VPC and writer bindings
only through reviewed deployment. Usage is bounded by one call and one
metadata reservation per approved job; no cron, model or external runtime.

Tests: `node --test test_private_producer.mjs`. Synthetic fixtures exercise
exact byte/HMAC verification, failed/ambiguous responses, concurrent replay,
denied browser/invalid metadata, forged, expired, altered or wrong-purpose
source permits, and an actual verified-provenance Worker with
SQLite schema. They do not establish account-specific live private ingress,
actual authorization, platform memory custody, provider write or owner release.
Before launch prove one explicitly approved synthetic object with real signed
crypto seal/store/restore readback and independent verified provenance, no
local download, denied anonymous requests, admission and one-use behavior.

Independent signer: see [the exact-source authorizer](README.source-authorizer.md).
