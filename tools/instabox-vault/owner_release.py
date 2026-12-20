"""Export orchestration for an authenticated owner edge, not a public handler.

The edge supplies a verified actor identifier after an explicit per-file
action, not a user-controlled HTTP header. Never register this primitive as a
public route or load it into chat. Only ciphertext leaves this function.
"""

import time
from dataclasses import dataclass

import custody_client
from claim_client import ClaimDenied
from browser_approval import BrowserOwnerContext, InvalidApproval, verify_browser_approval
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
    """Retained explicit owner-controlled detached-signature mode."""
    if type(binary_signature) is not bytes or not 0 < len(binary_signature) <= 8192:
        deny()

    def authorize(_grant):
        vault.check_name(vault.FINGERPRINT, config.signing_fingerprint)
        verify_signature(config.private_scratch, config.public_keyring,
                         config.signing_fingerprint, signed_permit, binary_signature)
        return None

    ciphertext, _ = _release(config, verified_actor, signed_permit, read_provenance,
                             restore_ciphertext, consume_claim, authorize, clock)
    return ciphertext


def release_browser(
    *,
    config,
    browser_policy,
    owner_context,
    signed_permit,
    approval_jws,
    read_provenance,
    restore_ciphertext,
    consume_claim,
    clock=time.time,
):
    """Use only a verified exact-artifact browser proof, with no mode fallback.

    The unregistered edge must supply owner_context from a recent same-origin
    explicit approval. None of its fields comes from file or chat request
    parameters, raw headers, or the proof itself. No signing key here.
    """
    ciphertext, _ = release_browser_window(
        config=config, browser_policy=browser_policy, owner_context=owner_context,
        signed_permit=signed_permit, approval_jws=approval_jws, read_provenance=read_provenance,
        restore_ciphertext=restore_ciphertext, consume_claim=consume_claim, clock=clock,
    )
    return ciphertext


def release_browser_window(
    *, config, browser_policy, owner_context, signed_permit, approval_jws,
    read_provenance, restore_ciphertext, consume_claim, clock=time.time,
):
    """Private handoff also checks the immutable proof window just before sending."""
    if type(owner_context) is not BrowserOwnerContext:
        deny()

    def authorize(grant):
        return verify_browser_approval(policy=browser_policy, context=owner_context,
                                       owner=config.owner_actor, approval=approval_jws,
                                       manifest=signed_permit, grant=grant, now=int(clock()))

    return _release(config, owner_context.actor, signed_permit, read_provenance,
                    restore_ciphertext, consume_claim, authorize, clock)


def _release(config, verified_actor, signed_permit, read_provenance,
             restore_ciphertext, consume_claim, authorize, clock):
    """Consume an exact durable grant before releasing ciphertext once only."""
    if (not config.owner_actor or type(verified_actor) is not str
            or verified_actor != config.owner_actor
            or type(signed_permit) is not bytes or not 0 < len(signed_permit) <= 2048):
        deny()
    try:
        vault.check_name(vault.OBJECT_ID, config.instance)
        manifest = vault.strict_json(signed_permit)
        if type(manifest) is not dict:
            deny()
        receipt = {key: manifest[key] for key in ("object_id", "sha256", "size_bytes")}
        obj, sha, size = custody_client.fields(receipt)
        grant = vault.approval_for(signed_permit, receipt, config.instance)
        window = authorize(grant)
        if window is not None and not window.live(int(clock())):
            deny()
        # Only a completed and verified ingestion receipt from protected
        # provenance can authorise even an internal read. A new signed
        # permit or a reservation alone does not prove custody acceptance.
        if custody_client.fields(read_provenance(obj)) != (obj, sha, size):
            deny()
        vault.approval_for(signed_permit, receipt, config.instance)
        if window is not None and not window.live(int(clock())):
            deny()
        ciphertext = restore_ciphertext(receipt)
        custody_client.check_bytes(ciphertext, sha, size)
        vault.approval_for(signed_permit, receipt, config.instance)
        if window is not None and not window.live(int(clock())):
            deny()
        expected = {"instance": config.instance, "grant": grant["grant"],
                    "object_id": obj, "sha256": sha, "size_bytes": size}
        actual = consume_claim(grant)
        now = int(clock())
        if (type(actual) is not dict or set(actual) != set(expected) | {"claimed_at"}
                or type(actual["size_bytes"]) is not int
                or {k: actual[k] for k in expected} != expected
                or type(actual["claimed_at"]) is not int
                or not grant["issued_at"] <= actual["claimed_at"] <= now < grant["expires_at"]
                or (window is not None and (not window.live(actual["claimed_at"]) or not window.live(now)))):
            deny()
        return ciphertext, window
    except (ClaimDenied, InvalidApproval, custody_client.CustodyUnavailable, vault.Denied, OSError, ValueError, KeyError, RecursionError):
        deny()
