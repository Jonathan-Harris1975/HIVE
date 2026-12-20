"""Verification helper for the registered producer, not an upload route."""

import hmac

from browser_approval import InvalidApproval, checked_segment
from custody_client import CustodyUnavailable, fields
from ingestion_claims import ID, json_bytes
from provenance_attestation import AttestationUnavailable, STATUS, RAW_PUBLIC as HEX, AUDIENCE, ISSUER, TYPE
from vault import strict_json, Denied


def verified_for_registration(gate, job_id, request_proof, status, body, response_proof, attestation):
    """Return only the registration envelope after checking the original HMAC.

    The dedicated writer must independently verify the purpose-specific
    Ed25519 attestation. Nothing from this helper authorises a file export.
    Never call with browser/chat proof values or log the supplied header.
    """
    try:
        if (status != 201 or type(body) is not bytes or not 0 < len(body) <= 512
                or type(job_id) is not str or not ID.fullmatch(job_id)
                or type(request_proof) is not str or not HEX.fullmatch(request_proof)
                or type(response_proof) is not str or not response_proof.isascii()
                or type(attestation) is not str or not attestation.isascii() or len(attestation) > 4096
                or attestation.count(".") != 2):
            raise ValueError()
        receipt = strict_json(body)
        if (type(receipt) is not dict or receipt.get("status") != STATUS or json_bytes(receipt) != body
                or not hmac.compare_digest(gate.response_proof(job_id, request_proof, body), response_proof)):
            raise ValueError()
        descriptor = dict(receipt)
        del descriptor["status"]
        obj, sha, size = fields(descriptor)
        raw_header, raw_body, raw_signature = attestation.encode("ascii").split(b".")
        header = strict_json(checked_segment(raw_header, 512))
        signed = strict_json(checked_segment(raw_body, 3072))
        signature = checked_segment(raw_signature, 86)
        expected = {"iss": ISSUER, "aud": AUDIENCE, "instance": gate.instance, "producer": gate.producer,
                    "object_id": obj, "sha256": sha, "size_bytes": size, "status": STATUS}
        if (obj != job_id or len(signature) != 64 or type(header) is not dict
                or set(header) != {"alg", "typ", "kid"} or header["alg"] != "EdDSA" or header["typ"] != TYPE
                or type(signed) is not dict or set(signed) != set(expected) | {"iat", "exp"}
                or type(signed["size_bytes"]) is not int
                or any(signed[key] != value for key, value in expected.items())):
            raise ValueError()
        return {"attestation": attestation}
    except (CustodyUnavailable, Denied, InvalidApproval, ValueError, TypeError, KeyError, RecursionError):
        raise AttestationUnavailable("Producer response unavailable or unverified") from None
