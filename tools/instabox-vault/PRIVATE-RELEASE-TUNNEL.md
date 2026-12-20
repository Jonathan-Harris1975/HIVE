# Optional existing-transport Cloudflare connector

**Off by default. No resource, token, deployment, public host or mesh changes
are made by this source.** The stock and default Docker target `transport`
and all crypto image targets are preserved. Only consider `transport-with-tunnel`
for the existing Frankfurt private ciphertext transport instance. This does
not add compute, a Koyeb public route, a generic mesh binding or another
always-on service. It does not run in the crypto/GnuPG service and never
receives a GPG key or any release, claim, issuer or provenance secret.

## Connector, role and secret controls

- The published official linux/amd64 `cloudflared` 2026.12.2 release is build-time
  SHA-256 pinned; no installer-at-start, floating latest or token in a build.
  Use only the existing remote-managed owner-release tunnel and one Workers
  VPC HTTP service pinned to `hive-vault-crypto.hive-vault.internal:8000`. The
  application relay still pins its route and bearer. Do not use a VPC Network
  binding or share it with HIVE Chat, enable public ingress/DNS, or route this
  through unrelated service credentials. The specific Cloudflare binding and
  pin are deployment controls, not a network filter implemented by the binary.
- Ordinary Koyeb unprivileged container mode only. A short trusted UID0 init
  needs CHOWN, SETUID, SETGID and SETPCAP in its **own** container boundaries
  for narrowly scoped bootstrap. It launches stock ciphertext payload
  UID/GID 10001 and connector UID/GID 10002 in different roles and then drops
  itself to UID/GID 10003. All three permanent roles verify zero effective,
  permitted, inheritable, bounding and ambient capabilities, empty groups
  and no-new-privileges. No SUID executable or file capabilities. No privileged
  mode or third service fallback. Process-UID isolation is not a second
  microVM boundary; the host/hypervisor remains part of the trust boundary.
- Transport receives only its fixed existing runtime environment, never the
  tunnel token. Connector gets only a minimal environment and a fixed CLI with
  an anonymous sealed memfd as its `--token-file`. It never receives the
  transport credential or other env. Maintainers must not put a real token in
  argv, shell history, logs, environment, image, Docker ARG, retained volume,
  repository, chat, or GitHub support. Use Koyeb encrypted secret
  interpolation **at runtime into a root:root 0400 file at
  /dev/shm/hive-vault-owner-release.token**, only after verifying the destination
  really is the direct tmpfs and is removable; a disk/bind/incorrect owner or
  unsupported configuration refuses connector startup. Runtime file is unlinked
  after copying to a credential-only sealed fd. Verify this property on the
  actual provider with a **dummy file before staging any real token**. Koyeb
  describes runtime config interpolation but does not guarantee tmpfs
  availability or provider-specific injection mechanics.
- Enabled explicitly via `HIVE_VAULT_RELEASE_TUNNEL_ENABLED=1` only in that
  optional image and only after private approval. The stock transport route
  remains independently healthy if token validation refuses; a disconnected
  tunnel cannot turn private custody into public ingress. Connector supervision
  backs off on reconnects only; it never retries a vault operation. Loopback
  status is `127.0.0.1:20241/ready`, no exposed port, debug request logging or
  public Cloudflare route. Keep the stock image digest for rollback.

## Validation before any true credential

1. Native Docker tests must prove actual distinct groups/uids, capabilities,
   cross-role access denial and direct tmpfs/memfd preparation under synthetic
   values, without privileged mode or network. Separately verify the actual
   existing Koyeb transport can execute that same unprivileged bootstrap,
   supports the isolated secret file and sustained outbound **UDP 7844**
   (explicit QUIC, not HTTP/2/TCP fallback), has spare RAM/CPU at existing
   tier during max-size synthetic custody/transfer, and keeps both services
   private. Worker Free plan's CPU/egress should also be checked at exact
   max-size synthetic transfer.
2. Only after readiness/config verification and approved secure secret delivery
   may the scoped token attach. Test connector health plus actual private
   Workers VPC `/readyz` round trip and release-disabled denial; no public
   route should appear. Koyeb transport health alone isn't proof of the tunnel.
3. Confirm the existing synthetic custody chain stays unchanged, then obtain
   a real owner's exact browser approval and synthetic encrypted end-to-end
   download at the proper separate stage. No plaintext input or real file.
   If UDP, caps, RAM-only credential delivery, exact VPC routing, budget, or
   control boundaries cannot be verified, keep owner release disabled. Do not
   widen ingress, turn on privileged mode, or add a third paid runner.

References: [Workers VPC Tunnel](https://developers.cloudflare.com/workers-vpc/configuration/tunnel/),
[Cloudflare run parameters](https://developers.cloudflare.com/tunnel/reference/run-parameters/),
[Koyeb runtime config files](https://www.koyeb.com/docs/build-and-deploy/config-files), and
[vendor cloudflared asset](https://github.com/cloudflare/cloudflared/releases/tag/2026.12.2).
