# Outbound owner ciphertext delivery (off by default)

No deployment, credential, hostname, third Koyeb instance, public Koyeb
route or vendor configuration is created by this change. This is the
crypto-side complement to the separately reviewed relay. Launch/acceptance
uses synthetic files only.

The existing nonroot crypto ASGI process can optionally start one outbound
runtime thread, not another listener or user. Set exactly one mode; both
fail closed if both are enabled or config is invalid:

- Existing inbound/VPC: HIVE_VAULT_PRIVATE_OWNER_DELIVERY_ENABLED=1;
- Outbound: HIVE_VAULT_OUTBOUND_OWNER_DELIVERY_ENABLED=1 and
  HIVE_VAULT_PRIVATE_OWNER_DELIVERY_ENABLED unset or 0. The old private
  owner-ciphertext-release endpoint remains 404; regular private crypto
  ingress and stock ciphertext transport remain unchanged.

Outbound additionally requires HIVE_VAULT_OUTBOUND_RELEASE_RELAY_HOST
equal to hive-vault-release-relay.jonathan-harris.online,
HIVE_VAULT_OUTBOUND_RELEASE_RELAY_ACCESS_ID and
HIVE_VAULT_OUTBOUND_RELEASE_RELAY_ACCESS_SECRET for that exact Access
service-only policy, and the independent HIVE_VAULT_OUTBOUND_RELAY_CLIENT_TOKEN.
Do not reuse any ingress, old VPC caller, transport, evidence, provenance,
ingestion or export claim credential. Use the existing exact independent
signed browser proof, verified custody and D1 claims settings unchanged.
The runtime remains unavailable unless the export claim is enabled and
all configured role segregation checks pass.

## Exact boundary

- Direct verified TLS 1.3 to the fixed approved hostname; no proxy, redirect,
  browser cookie or Origin. Send Access's two service headers and a dedicated
  Authorization Bearer on both new egress requests. Do not open a Koyeb
  hostname or route for this. The same pinned Access client plus the
  configured broker's immutable vault instance determine control identity.
- WSS /v1/runtime-control carries only a canonical JSON text frame, exactly
  {delivery_id,epoch,expires_at,instance,ticket}. The four IDs are lowercase
  hex, 32 digits except the 64-digit ticket; expiry UTC epoch seconds and
  no more than 25 seconds away. The worker attempts one frame per socket.
  A disconnected runtime/owner, replay or bad frame never triggers a retry.
- Runtime calls the **existing** exact evidence lease, pinned browser JWS and
  separate verified provenance, ciphertext readback digest/size and existing
  atomic D1 claim. A failure/timeout may already have consumed evidence/claim;
  the result must fail closed and never be retried. Recheck activity and
  signed expiry before sending any bytes and while the connection is held.
- Direct HTTPS POST /v1/runtime-ciphertext: canonical metadata in headers
  X-Vault-Ticket, X-Vault-Epoch, X-Vault-Sha256 and X-Vault-Release-State
  claim-consumed, application/octet-stream, fixed exact Content-Length,
  no transform or redirect, only 1–9 MiB ciphertext. No files, queue, body
  snippets or headers retained/logged by this client. The approved relay
  independently bounds/re-hashes the full bytes before returning onward.
- Success is only the exact no-store JSON acknowledgement
  {"status":"verified-ciphertext-handed-off"}; the control link remains
  live through that acknowledgement. No implied browser receipt, save or
  durable message. Reconnecting the idle control socket is allowed only
  for independent later tickets; the outbound work and POST are never
  repeated. No switch back to alternate release modes.

Use a credential-isolated service-only Access deployment on the exact
approved hostname. Validate pinned certificate, separate identities, owner
disconnect closure, no public Koyeb route, actual WSS and HTTP wire including
response headers, exact signed expiry and final same-origin synthetic
download. Confirm maximum-size synthetic ciphertext and headroom on the
existing pair and Worker quotas before enabling. Native test fixtures
exercise an established pinned WebSocket library over a socket pair and
existing browser proof/release verification with disposable values, not
live Access, Koyeb, actual owner approvals or a download.
