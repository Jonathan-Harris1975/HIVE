# Staged SAGE ciphertext custody

The default remains native private Koyeb transport. The independently
authenticated SAGE alternative is disabled until explicitly provisioned:
`HIVE_VAULT_CUSTODY_SAGE_ENABLED=1` and
`HIVE_VAULT_SAGE_CUSTODY_TOKEN` (independent 43–86 character base64url bearer;
never reused for ingestion, owner approval, transport, claim or evidence).
Only the crypto supervisor projects this token into the runtime.

The fixed TLS-verified destination is
`https://sage.jonathan-harris.online/v1/egress/hive-vault/custody/objects/<id>`.
Store uses PUT with bounded ciphertext (1–33 MiB), restore uses POST on
`/restore` with Content-Length 0. Both require the 32-character lowercase hex
object ID, exact SHA-256 and size headers. The edge bearer is distinct from the
transport bearer carried in X-Sage-Upstream-Authorization. The edge must
authorize that narrow operation, remove its own identity, and pass the
transport identity only to the fixed private transport's `/v1/objects/...`
path. The relay cannot expose health, arbitrary URLs, owner ingress, release,
export, plaintext, keys, credentials beyond the dedicated authorization
headers, or an unbounded body. No authorization/body logging. Return only
the existing bounded exact storage receipt or known-length ciphertext with
its matching SHA-256. No automatic retry, redirect, proxy, or native fallback
after SAGE selection. Existing GnuPG, durable claims, verification and owner
approval boundaries remain unchanged.

This code does not establish the Worker, private binding, connector route,
service reachability or deployment settings. Before enabling, prove exact
connector-to-private-transport connectivity, issuer-specific authentication,
bounded streaming and timeouts matching the existing 185-second adapter /
200-second socket budget, denial of public Koyeb origin and invalid roles,
and synthetic custody PUT/readback (including checksum failure and
uncertain result). No real file or key is required. Preserve the previous
disabled deployment and roll back only through a governed settings change;
never silently retry an uncertain custody mutation through another route.
The two vault Koyeb services remain private. The existing separately scoped
D1/owner evidence brokers and official InstaBox CLI HTTPS API are unchanged;
this adapter is not a claim that their external egress has been migrated.
