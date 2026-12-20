# Independent restart-safe keyring bootstrap candidate

No identities, production keys, runtime changes or infrastructure are
created by this code. Existing crypto entrypoints do not automatically run
this wrapper. Use it only on an approved isolated Koyeb crypto service,
not the owner-signing or chat process, transport, GitHub, or a workstation
that must remain online.

## Required key custody and process boundary

- Only a dedicated, verified GnuPG certificate is eligible. Use one
  offline primary certificate and one exact encryption-capable subkey
  selected for the crypto runtime. Import a public export, and separately
  a GnuPG **secret-subkey-only** export with a dummy/unusable primary. Do
  not provide a full private-key export, a signing key or unrelated keys.
  A usable protected runtime subkey and trusted noninteractive custody
  are required; if a passphrase/agent prompt would be needed this candidate
  fails closed. Never paste key material into chat, a shell command, Git or
  deployment metadata. A separate reviewed enrollment must establish the
  exact key identities and env injection/rack trust.
- Pin `HIVE_VAULT_GPG_PRIMARY_FINGERPRINT` and existing
  `HIVE_VAULT_ENCRYPTION_FINGERPRINT` out of band. Do not let a request or
  supplied export choose them. A rather strict bootstrap checks both full
  fingerprints, public capabilities/non-expiry, absence of secret keys in
  the public home, the primary offline marker and the single local usable
  decryption subkey. Before serving, also perform an in-memory GnuPG round
  trip of known synthetic bytes. Each runtime restart gets new keyring
  paths; it never reuses a stale, pre-existing home.
- If the approved provider supports appropriate secret visibility, inject
  only into this bootstrap process `HIVE_VAULT_GPG_PUBLIC_EXPORT_B64` and
  `HIVE_VAULT_GPG_SECRET_SUBKEY_EXPORT_B64` from the dedicated protected
  custody service. They are canonical base64 values containing at most
  64 KiB each. GnuPG imports through stdin without shell expansions,
  without either blob appearing in argv or being written to an import
  file. Public and decryption homes are separate, mode 0700, owned by
  the non-root crypto UID on the deepest verified `/dev/shm` tmpfs. A
  symlink, missing/no kernel proof, observed swap or wrong permission
  denies startup. No persistent-volume, host-disk, alternate key, or
  export fallback.
- Rebuild the serving environment using a fixed allowlist and an actual
  `execve` into a **new process image**, then reapply Linux dumpability
  and core-dump limits before serving. A Python dictionary deletion alone
  would not remove the initial process environment from `/proc`.
  The serving environment keeps required role-specific network tokens
  only; it never keeps the GnuPG imports or unrelated provider credentials.
- Host and platform administrators, as well as the early secret injection
  control plane, remain inside this trust boundary. Kernel observations
  cannot establish provider-side memory protection or that no outside
  snapshot exists. Verify no plaintext/key snapshots, crash collectors,
  script tracing or privileged shared UID, and fail rather than adding
  privileges or using an ordinary disk to make it work. Ciphertext
  provenance and browser signer keys are separate purposes. The optional
  provenance signer hand-off below is separate from both GnuPG and the
  browser signer. The browser signing key never belongs in this process.

Choose the isolated `crypto-service-bootstrap` Docker target explicitly
and set `HIVE_VAULT_GPG_BOOTSTRAP_ENABLED=1` before it will import. The
ordinary `crypto-service` target is unchanged. An unconfigured bootstrap
image exits without opening a port. It re-enters the
same bootstrap module with a fixed internal serving argument under the
scrubbed environment, uses only the private ASGI mux on port 8000, starts
single-worker Uvicorn without an access log, and retains all existing
application role and route activation flags. No public route is added. Once serving finishes or fails, the wrapper stops
its GnuPG agents and removes its verified tmpfs homes as a best effort.
An uncatchable kill cannot run cleanup and must be covered by provider
container teardown; verify that before production use.

## Separate verified custody signer (optional, default off)

Only the isolated, immutable prebuilt crypto image may opt in with
`HIVE_VAULT_PROVENANCE_SIGNER_BOOTSTRAP_ENABLED=1`, crypto enabled, and
attestation enabled. Also pin `HIVE_VAULT_PROVENANCE_KEY_ID` and the exact
lowercase public Ed25519 `HIVE_VAULT_PROVENANCE_PUBLIC_KEY` (32 bytes in hex).
The independently verified writer receives only that public pin; the
producer receives neither key. Never reuse the browser signing key.

The one separate Koyeb runtime secret reference
`HIVE_VAULT_PROVENANCE_SIGNER_PKCS8_B64` is canonical base64 of exactly
48 bytes of Ed25519 PKCS#8 DER. Do not expose it as a Git/Docker build
variable, CLI argument, checked-in file, shell transcript or log. Use the
approved provider's encrypted runtime secret injection directly; this is
not a substitute for checking its host-admin and lifecycle trust. If
actual deployment cannot prove a trusted prebuilt-image runtime-only
secret path, leave this option off.

The runtime verifies the private key's exact public pin before writing
to an exclusive mode-0400 file in a mode-0700 directory inside this
boot's verified no-swap tmpfs. The serving process is replaced with
`execve` and never inherits the injected key bytes. It verifies the same
fresh mount, file shape and public pin before serving. Every start
creates a separate tree; active signers cannot fall back to stale files
or the previously supported external mount. Graceful cleanup removes
only this boot's verified tree. Provider teardown after an uncatchable
kill and host-level memory safety still require independent evidence.

## Evidence required

`test_crypto_bootstrap.py` covers mocked mount and GnuPG faults plus a real
local kernel exec environment-marker check using only dummy bytes.
`test_crypto_bootstrap_real.py` uses throwaway GnuPG keys on a Linux test
runner, verifies a real secret-subkey-only export works, and refuses a
full private-primary export. Passing synthetic CI does not prove Koyeb's
tmpfs/swap/mount/security properties or that production secrets are enrolled.
Verify those independently, then test a restart and existing dummy
seal/store/restore using the exact deployed isolated image. No key data
or restored file goes to production until all role/approval gates pass.

Primary documentation: [GnuPG key commands and offline primary export](https://www.gnupg.org/documentation/manuals/gnupg/Operational-GPG-Commands.html)
and [GnuPG machine-readable key status fields](https://github.com/gpg/gnupg/blob/master/doc/DETAILS).
