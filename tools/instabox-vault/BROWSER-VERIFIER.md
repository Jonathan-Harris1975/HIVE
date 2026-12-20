# Browser owner approval verifier: not a route

`owner_release.release_browser` is a separate, explicit release mode. It does
not replace GnuPG encryption, the detached-signature mode, or the durable
export claim. It is not loaded by chat, private ingestion, or custody transport,
and this module does not register an endpoint, issue approvals, or send files.

## Trusted handoff

Use a dedicated same-origin owner approval screen with a fresh independently
verified owner sign-in/step-up and an **explicit** per-file confirmation showing
the exact approved ciphertext. Browser JS, caller-supplied headers or fields,
ordinary sessions shared with chat, and a GitHub PR approval are not trusted
identity sources. The authenticated edge must construct `BrowserOwnerContext`
from its own verified server state, never from the proof, form fields, direct
HTTP headers, or an object selected by the requester. Its fields are the pinned
owner actor (canonical stable ID, not an email address), the exact dedicated
HTTPS origin, a server-generated single-session nonce (32 random bytes in
canonical unpadded base64url), and the UTC epoch second of the owner
authentication/step-up. Keep token, claim and routing credentials separate.

Pin `BrowserPolicy` server-side: one issuer, one string audience, one owner
origin, one key ID, exactly 32 raw bytes of the corresponding Ed25519 public
key. The **private** signing key belongs to the separate owner-approval
authority, never the release runner, HIVE Chat, custody service or repository.
Do not allow a request to select another issuer, algorithm, audience or key.
No JWKS URL fetch or dynamic trust fallback is performed here.

## Compact JWS contract

All three compact JWS segments use canonical unpadded base64url. Protected
headers contain exactly `alg: "EdDSA"`, the pinned `kid`, and
`typ: "hive-vault-approval+jwt"`. Signed claims contain exactly:

- `iss`, `aud`, `sub`: pinned issuer, audience and owner actor.
- `nonce`: exact approval-session nonce from trusted authenticated edge state.
- `iat`, `nbf`, `exp`: UTC epoch seconds as JSON integers. The time must be
  current for the dedicated owner verification, within the manifest's
  interval, and no more than 90 seconds from authentication or issuance.
- `instance`, `grant`, `object_id`, `sha256`, `size_bytes`, `action`: exact
  immutable deployment and ciphertext approval manifest values; the only
  supported action is `export-ciphertext`.
- `manifest_sha256`: lowercase SHA-256 digest of the **exact approved
  manifest bytes**. Do not reserialize those bytes before release.

Verification uses OpenSSL 3 Ed25519 via `/usr/bin/openssl` on Linux with
`memfd_create`; no shell, temporary filesystem key file, private key,
sensitive argument value, or verifier output. An unavailable verifier is
treated as an invalid approval. Compile and test the intended isolate image
with this dependency before rollout.

Only a durable, independently confirmed ingestion provenance record matching
the ciphertext ID, digest and size may permit a custody restore. The exact
readback must match. Then a matching, one-use remote export claim must succeed
before any ciphertext can be returned. Recheck the approval window before
claim and after consume; an expired result is denied even if the grant is
already consumed. Do not replay or fall back to another mode or a local file
ledger when provider state is uncertain. Never return plaintext or a reusable
provider/storage link. This code alone does not establish a recovery or
download path.

Run `python3 -B test_browser_approval.py` in this directory to exercise real
Ed25519 verification using throwaway owner and wrong-owner test keys. Default
deployment stays off. Activation still needs the dedicated browser issuer,
enrolled public key, independently proven protected provenance, an
authenticated owner download edge and live dummy round-trip evidence.
