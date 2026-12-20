# Private file runner (GnuPG; not deployed)

This is a standalone Linux operator tool. It is not imported by HIVE Chat, added
to the HIVE container, or registered as an HTTP service. It does not connect to
InstaBox, create keys, authorise an export, invoke a model, or move an existing
`.age` object. A separately reviewed deployment and transfer adapter are required.

## Roles and preflight

- Seal on a dedicated private runner with the recipient's **public encryption
  key**. Use the exact encryption-capable key fingerprint, verified out of band.
- Keep the private decryption key only on its isolated decrypt runner. Keep the
  owner’s signing key separately under the owner's sole control. The export
  runner receives only the owner's public verification certificate and the
  pinned full signing-key fingerprint, not a key that can approve an export.
- Run unprivileged, with network egress denied, no HIVE Chat/process sharing, no
  core dumps, no unencrypted swap/hibernation, and no snapshots that capture
  plaintext inputs or GnuPG private key material. A POSIX supervisor must hold
  configuration and command arguments fixed for each role; all CLI access runs
  under a trusted service UID. Never expose these commands as arbitrary user
  arguments, shell execution, web endpoints, or a public repository runner.
- Pre-create the absolute, non-symlink root and private `objects`, `used`, and
  `exports` directories as that UID, each mode 0700, on private local POSIX
  storage with durable directory fsync and atomic links. Pre-create private key
  homes as 0700, hydrate only approved key material and use a patched supported
  GnuPG release at `/usr/bin/gpg`. Verify OS/mount/UID boundaries separately. The
  `used` directory must survive restarts and restore; restoring older state
  without the current receipts is not allowed.
- The service supervisor, not each request, sets `HIVE_VAULT_ENABLED=1`,
  `HIVE_VAULT_ROOT` and exactly one `HIVE_VAULT_ROLE` (`seal`, `verify`, or
  `export`). Do not enable runtime jobs until Linux acceptance is complete.
  Pin `HIVE_VAULT_ENCRYPTION_KEYRING` and `HIVE_VAULT_ENCRYPTION_FINGERPRINT`
  for the seal role, `HIVE_VAULT_DECRYPTION_KEYRING` for the verify role, and
  `HIVE_VAULT_OWNER_PUBLIC_KEYRING`, `HIVE_VAULT_OWNER_SIGNING_FINGERPRINT` and
  `HIVE_VAULT_INSTANCE` for the export role. None are request flags. Do not
  allow an untrusted caller to set process environment variables, pick
  command arguments or use a shell as the runner's service UID. Keys,
  secrets and raw input never go in CLI options, logs, source control, or
  the transport user's account. Use out-of-band key enrolment; no live
  trust anchor, authenticated approval handoff or scheduler is created here.

## Commands

The input is a private regular file, at most 32 MiB. The tool reads this input in
memory, encrypts it with GnuPG and writes only the new encrypted artifact. The
original's source lifecycle is a separate trusted producer responsibility. Do not
stage source plaintext on a persistent disk for this workflow. Disable shell
tracing for operational commands.

```sh
python3 vault.py seal --input "$PRIVATE_INPUT"
python3 vault.py verify-decryption --object-id "$OBJECT_ID"
```

`seal` returns only opaque object ID, SHA-256 and byte size. Transfer may only
access a dedicated ciphertext spool, not the seal/decrypt processes or their
keyrings. Transport to/from InstaBox must round-trip and reconcile ID/hash/size
against protected provenance before trusted staging at `objects/<id>.gpg` with
mode 0600. Transfer must not overwrite objects, access existing `.age` files,
or have a way to export to the user's device. See [the separate
handoff instructions](TRANSPORT.md). An intact ciphertext is not
proof of its provenance unless tied to that trusted receipt.

`verify-decryption` performs GnuPG decryption with integrity checking, discards
the plaintext stream without creating a file, and reports only status and
ciphertext metadata. It is a recovery check, not an unredacted analysis
interface. A live in-memory consumer needs its own scope and isolation review.

For a local download have the runner issue a new per-file request. The instance
ID is a stable random 32-character lowercase hexadecimal identifier for **this
deployment**, provisioned once outside the repo and pinned by the supervisor.

```sh
umask 077
python3 vault.py export-request --object-id "$OBJECT_ID" > approval.json
```

The owner verifies the instance, the exact ciphertext ID/hash/size, the purpose
and expiry in an authenticated channel. On the owner's trusted signing system,
the owner signs that exact file (no editing/reserialisation). Then return
**only** the signed request and detached signature to the private runner.
Never put the signing key on the server. An unattended worker cannot sign.

```sh
gpg --no-textmode --local-user "${OWNER_SIGNING_FINGERPRINT}!" \
  --output approval.sig --detach-sign approval.json
```

On the runner, stage the returned request and signature in a private folder
with mode 0600 and submit:

```sh
python3 vault.py export --object-id "$OBJECT_ID" \
  --permit /protected/inbox/approval.json --signature /protected/inbox/approval.sig
```

The runner requires a binary detached signature from the pinned key and checks the instance, exact bytes, and
ten-minute maximum expiry. It durably consumes that permit before writing the
private `exports/<id>.gpg` handoff. Duplicate requests, failed publishes after
consumption and competing calls cannot reuse that permit. Start over with a
new owner approval for another handoff. A separate trusted, request-bound
delivery adapter is required to send that artifact to the owner; this CLI
does not perform or claim a download. It never exports plaintext. Do not share
the staging directory as a general download endpoint. This control protects
the workflow, not against direct administrator access to the machine or the
underlying encrypted store.

## Verification

Run `python3 -B tools/instabox-vault/test_vault.py` as an unprivileged user with
GnuPG, private Unix socket support, and disposable test data. Tests generate
throwaway keys in temporary directories and do not need network, credentials,
a provider account, or live HIVE access. A production sign-off also requires
actual runner custody/isolation, owner key enrolment, authentication and export
delivery, and a successful ciphertext-only InstaBox readback. Keep automatic
jobs and live exports off until those independent checks pass.
