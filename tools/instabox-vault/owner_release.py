"""Export orchestration for an authenticated owner edge, not a public handler.

The edge supplies a verified actor identifier after an explicit per-file
action, not a user-controlled HTTP header. Never register this primitive as a
public route or load it into chat. Only ciphertext leaves this function.
"""

import time
from dataclasses import dataclass

import custody_client
from claim_client import ClaimDenied
import vault


@dataclass(frozen=True)
class ReleaseConfig:
    instance: str
    owner_actor: str
    signing_fingerprint: str
    public_keyring: object
    private_scratch: object


class ExportDenied(Exception):
    pass


def deny():
    raise ExportDenied("Export unavailable or not approved")


def release(
    *,
    config,
    verified_actor,
    signed_permit,
    binary_signature,
    read_provenance,
    restore_ciphertext,
    consume_claim,
    verify_signature=vault.verify_owner,
    clock=time.time,
):
    """Return exact encrypted bytes only after owner's one-use approval.

    `consume_claim` calls the isolated, authenticated append-only ledger. A
    missing, ambiguous, inconsistent, expired or previously consumed result
    prevents release; there is no local fallback. A successful claim followed
    by a disconnected download remains consumed.
    """
    if (not config.owner_actor or type(verified_actor) is not str
            or verified_actor != config.owner_actor
            or type(signed_permit) is not bytes or not 0 < len(signed_permit) <= 2048
            or type(binary_signature) is not bytes or not 0 < len(binary_signature) <= 8192):
        deny()
    try:
        vault.check_name(vault.OBJECT_ID, config.instance)
        vault.check_name(vault.FINGERPRINT, config.signing_fingerprint)
        manifest = vault.strict_json(signed_permit)
        if type(manifest) is not dict:
            deny()
        receipt = {key: manifest[key] for key in ("object_id", "sha256", "size_bytes")}
        obj, sha, size = custody_client.fields(receipt)
        grant = vault.approval_for(signed_permit, receipt, config.instance)
        verify_signature(config.private_scratch, config.public_keyring,
                         config.signing_fingerprint, signed_permit, binary_signature)
        # Only a completed and verified ingestion receipt from protected
        # provenance can authorise even an internal read. A new signed
        # permit or a reservation alone does not prove custody acceptance.
        if custody_client.fields(read_provenance(obj)) != (obj, sha, size):
            deny()
        ciphertext = restore_ciphertext(receipt)
        custody_client.check_bytes(ciphertext, sha, size)
        vault.approval_for(signed_permit, receipt, config.instance)
        expected = {"instance": config.instance, "grant": grant["grant"],
                    "object_id": obj, "sha256": sha, "size_bytes": size}
        actual = consume_claim(grant)
        if (type(actual) is not dict or set(actual) != set(expected) | {"claimed_at"}
                or type(actual["size_bytes"]) is not int
                or {k: actual[k] for k in expected} != expected
                or type(actual["claimed_at"]) is not int
                or not grant["issued_at"] <= actual["claimed_at"] <= int(clock()) < grant["expires_at"]):
            deny()
        return ciphertext
    except (ClaimDenied, custody_client.CustodyUnavailable, vault.Denied, OSError, ValueError, KeyError, RecursionError):
        deny()
