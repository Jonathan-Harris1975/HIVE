# Independent exact-source authorization

This route-less Worker is a distinct account-administration trust role, not
the seal producer, crypto provenance signer, HIVE Chat, or its input service.
The default HTTP entrypoint denies and there are no public or preview routes.
Only the separately reviewed source-input role may hold
`VaultApprovedSourceAuthorization`. It cannot configure the signer.

Before issuing a permit, the trusted administrator must independently establish
the exact source bytes/digest and size, an immutable job and approval ID, the
current producer and instance, and a bounded deadline. Install those pins in
one guarded version, using a unique Ed25519 key held by this signer alone
(PKCS8 hex secret, 32-byte raw public pin; never export the private key). The
producer receives the public pin only. No user data, digest or key is committed
to source; both signing and producer gates remain off until exact deployment
proof and approved source/wake readiness. The privileged configuration owner
is the approval authority; the input role is not.

The named role accepts only a 512-byte bounded JSON POST to the exact internal
path with the four fields `authorization_id`, `job_id`, `source_sha256`,
`size_bytes`. The entire tuple must equal the independently deployed pins.
It cannot reconfigure, enrol, list or reset jobs. The single fixed-name (independent of configured producer instance)
SQLite object durably consumes both approval ID and job ID before signing
the 90-second permit. Expired, mismatched, duplicate and uncertain calls deny
or hold; no replay on response loss, even after restart or changed config (including producer instance rotation).
Stored tombstones contain opaque IDs only. The key pair is verified before
consumption and the exact canonical signed permit is checked before return.

The initial configuration is default-off, with no pins or key. One approved
source is not a general-purpose input API. For automated future source intake,
enrol a separately governed trusted control-plane source approval policy;
never let the input role self-select the approved job or digest. Exact
readback, provider custody and guarded power admission are still mandatory.
The local integrated fixture uses generated synthetic keys and synthetic bytes;
no production file, provider I/O, source secret or activation.

Run `node --test test_source_authorizer.mjs test_private_producer.mjs`.
