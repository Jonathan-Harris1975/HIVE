# Optional InstaBox CLI custody adapter

This is an internal transport, not a user download command or an approval
issuer. Leave it off until the separate production identities, network policy,
persistent approval ledger and owner export handoff are verified. Keep the
cryptographic runner, export handoff and transport process distinct. Do not
mount the GnuPG keyrings or plaintext intake into the transport process, or give
it access to the operator export handoff. Use a fixed internal service handoff
that stages only ciphertext and the trusted receipt into the receiving service's
private directory. Neither this adapter nor the test fixtures implement that
deployment or an automatic queue.

## Install and pin

Use the official [InstaBox CLI](https://instabox.sh/docs/reference/cli). For Linux
amd64, the checked package was `instabox@0.8.837` (binary version
`0.8.837+46fe3ffcea`). Fetch with package scripts disabled and verify the
registry tarball SHA-512 before extraction:

```text
v0ovi46HDDLvktDqXZyGBnaag54JkLaLIChUPEpKYokXzsAHYynfWy9Qdb26QURUE2MwcmUjRnW1Nj+2TbteFA==
```

The value above is base64, without the registry's `sha512-` prefix. Extract only
`package/cli/instabox-linux-amd64` and `package/cli/SHA256SUMS`. Verify the
binary against its SHA256SUMS entry; then provision it at the immutable executable
path `/opt/instabox/0.8.837/instabox`. Do not use auto-update in the runner.

## Machine and transfer

- Restrict the transfer identity to a dedicated ciphertext-only workspace.
  InstaBox's documented `machines:write` is **workspace-wide** and permits
  more than transfers, including machine execution, creation and lifecycle
  changes. Do not attach it to broad HIVE/AIMS processes, store it in GitHub,
  or issue it for a workspace containing unrelated services or credentials.
  Never reuse an owner session or a workspace-admin key. Until isolated
  custody is confirmed, keep unattended CLI transfer disabled.
- Use an explicit machine ID and configure the transport as an unprivileged
  service with two owned, private, nonsymlink directories:
  `HIVE_INSTABOX_TRANSPORT_HOME`, `HIVE_INSTABOX_CIPHERTEXT_SPOOL`. Set
  `HIVE_INSTABOX_MACHINE` and inject the restricted `INSTABOX_API_KEY` only into
  this service. No key on a command line or in a repo. Deny public ingress and
  restrict egress to required documented official InstaBox endpoints; verify
  exact client needs in a dummy test before allowing real data. Explicit
  `HIVE_INSTABOX_TRANSPORT_ENABLED=1` is required.
- Invoke `instabox_transport.py store` or `instabox_transport.py restore-internal`
  with the trusted exact GnuPG seal receipt JSON on stdin. The spool file is
  `<object_id>.gpg`; the fixed remote folder is `/data/home/.hive-gpg-vault`.
  No existing `.age` file, key, or vault is part of the workflow.
- The receive path validates size and digest, never overwrites a different
  existing object, and sends no byte payload to stdout. The result is metadata
  only. The Linux process applies a 33 MiB cap to individual files written by
  the CLI and validates the restored file before publishing it. Official CLI
  copy mode handling still requires a live synthetic test. The OpenPGP header check is not cryptographic validation; never let
  untrusted parties write to the spool or receipt channel. Only the isolated
  GnuPG process can authenticate and verify a decryption.
- Use one synthetic end-to-end acceptance event: seal, store, restore into an
  empty protected internal spool, compare the receipt and verify decryption.
  Demonstrate unsigned, expired, different-file and reused approvals cannot
  stage an export. Demonstrate a real owner-authorised file handoff separately;
  verification, a provider copy, and staging are not delivery.
