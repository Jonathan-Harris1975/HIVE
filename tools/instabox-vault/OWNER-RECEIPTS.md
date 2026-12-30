# Selected owner delivery custody (staged)

HIVE_VAULT_OWNER_RECEIPTS_ENABLED=1 opts into the staged owner receipt protocol,
only with a valid durable workspace/lifecycle fence and independently configured
SAGE authority. Off or absent preserves the prior behavior. Roll out all
corresponding SAGE and HIVE-UI contracts before enabling. Never enable just
because source tests pass. Existing direct owner download and outbound relay
remain mutually exclusive.

The outbound control socket authenticates as before but advertises offer-v1.
An idle socket has no admitted work or dispatch authority. A strict offer is
nonmutating; the runtime atomically reserves local admission and durably begins
the offered delivery with exact boot/admission epoch/work/delivery identities.
It accepts the offer only after an exact durable response. The separate trusted
relay must verify/bind the admitted identity and persist the one-use dispatch
before issuing a ticket. A drain before admission denies; a drain after admission
must wait for the admitted operation. The runtime never receives a provider
action, never repeats a claim, and never treats no-frame, timeout, disconnect,
failure or even a successful ciphertext ACK as a terminal receipt.

Inbound owner delivery parses the exact bounded opaque delivery ID before durable
admission, then binds it before evidence/grant consumption. Its internal response
only adds work identity for the separately trusted gateway; the browser must not
receive that boot or work metadata. A malformed request has no data effect; any
uncertain post-admission outcome remains held.

Only an independently authenticated owner-receipt authority may reconcile after
exact relay evidence and actual ciphertext possession validated at the browser
against a random challenge. No role-issued terminal for delivery-bound work.
No assumption about saving a file to the device, no plaintext/file data in
receipts, no automatic replay when a response is uncertain. Local accounting
and provider_pause_safe=false retain their existing semantics.

## Closed boot adoption evidence

The existing narrow authenticated local GET
/admin/lifecycle/boot-custody-proof/<requestId> reads only a configured, closed
boot with zero local active operations. requestId is a fresh one-use challenge
from the independent SAGE adoption authority, not a caller-selected service or
provider action. The exact metadata has version, role, requestId, bootId,
localIntentId, phase, admission, configured, active, observedAt and proof.
proof is lowercase HMAC-SHA256 over ASCII domain
vault-boot-custody-proof/v1 followed by newline then compact sorted JSON of
the other fields, signed with the distinct role work-custody token. Never uses
the MAST lifecycle control key or discloses the role key. New boot adoption
requires boot_closed and null localIntentId. Drain evidence is distinct for
same-boot restoration. SAGE must independently validate freshness, nonce,
exact release, all historical/demand/gate evidence and one-use adoption;
the local HMAC is not a power or data permission.
