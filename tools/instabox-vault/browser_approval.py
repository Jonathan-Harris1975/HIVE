"""Verify a short-lived owner browser approval, never issue one."""

import base64
import binascii
from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import hmac
import os
import re
import subprocess

from vault import Denied, strict_json

MAX_AGE = 90
MAX_PROOF = 4096
TYPE = "hive-vault-approval+jwt"
B64 = re.compile(rb"[A-Za-z0-9_-]+")
KID = re.compile(r"[A-Za-z0-9_-]{8,80}")
TOKEN_TEXT = re.compile(r"[!-~]{1,200}")
ORIGIN = re.compile(r"https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")
HEX_256 = re.compile(r"[0-9a-f]{64}")
EXPECTED = {"iss", "aud", "sub", "iat", "nbf", "exp", "nonce", "instance", "grant", "object_id",
            "sha256", "size_bytes", "action", "manifest_sha256"}
# RFC 8410 SubjectPublicKeyInfo wrapper for exactly 32 raw public bytes.
ED25519_SPKI = bytes.fromhex("302a300506032b6570032100")


class InvalidApproval(Exception):
    pass


def reject():
    raise InvalidApproval("Browser approval unavailable or invalid")


@dataclass(frozen=True)
class BrowserPolicy:
    issuer: str
    audience: str
    origin: str
    key_id: str
    public_key: bytes


@dataclass(frozen=True)
class BrowserOwnerContext:
    """Produced only by the trusted edge's dedicated owner approval flow."""

    actor: str
    origin: str
    nonce: str
    verified_at: int


@dataclass(frozen=True)
class ApprovalWindow:
    starts_at: int
    ends_at: int

    def live(self, time_seconds):
        return type(time_seconds) is int and self.starts_at <= time_seconds < self.ends_at


def checked_segment(segment, limit):
    if not isinstance(segment, bytes) or len(segment) > limit or not B64.fullmatch(segment):
        reject()
    try:
        raw = base64.b64decode(segment + b"=" * (-len(segment) % 4), altchars=b"-_", validate=True)
    except (ValueError, binascii.Error):
        reject()
    if base64.urlsafe_b64encode(raw).rstrip(b"=") != segment:
        reject()
    return raw


def text_matches(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def openssl_verify(public_key, signing_input, signature):
    """Use the OS Ed25519 verifier with public/test metadata only; no temp files."""
    try:
        with ExitStack() as stack:
            paths = []
            fds = []
            for name, data in (("public", ED25519_SPKI + public_key), ("message", signing_input),
                               ("signature", signature)):
                fd = os.memfd_create("hive-vault-browser-" + name, flags=os.MFD_CLOEXEC)
                stack.callback(os.close, fd)
                if os.write(fd, data) != len(data):
                    reject()
                os.lseek(fd, 0, os.SEEK_SET)
                fds.append(fd)
                paths.append(f"/proc/self/fd/{fd}")
            result = subprocess.run(
                ["/usr/bin/openssl", "pkeyutl", "-verify", "-rawin", "-pubin", "-keyform", "DER",
                 "-inkey", paths[0], "-in", paths[1], "-sigfile", paths[2]],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                pass_fds=tuple(fds), timeout=5, check=False,
                env={"LANG": "C", "LC_ALL": "C", "PATH": "/usr/bin:/bin"},
            )
            if result.returncode:
                reject()
    except (AttributeError, OSError, subprocess.SubprocessError):
        reject()


def verify_browser_approval(*, policy, context, owner, approval, manifest, grant, now):
    if (type(policy) is not BrowserPolicy or type(context) is not BrowserOwnerContext
            or not text_matches(TOKEN_TEXT, owner) or context.actor != owner
            or not text_matches(TOKEN_TEXT, policy.issuer) or not text_matches(TOKEN_TEXT, policy.audience)
            or not text_matches(ORIGIN, policy.origin) or context.origin != policy.origin
            or not text_matches(KID, policy.key_id) or type(policy.public_key) is not bytes
            or len(policy.public_key) != 32 or type(context.verified_at) is not int
            or type(now) is not int or not 0 < context.verified_at <= now < context.verified_at + MAX_AGE
            or type(context.nonce) is not str or len(context.nonce) != 43 or not context.nonce.isascii()
            or type(approval) is not str or not 0 < len(approval) <= MAX_PROOF or not approval.isascii()
            or type(manifest) is not bytes or not 0 < len(manifest) <= 2048):
        reject()
    if len(checked_segment(context.nonce.encode("ascii"), 43)) != 32:
        reject()

    try:
        header_segment, body_segment, sig_segment = approval.encode("ascii").split(b".")
        header = strict_json(checked_segment(header_segment, 512))
        body = strict_json(checked_segment(body_segment, 3072))
        signature = checked_segment(sig_segment, 86)
        if (type(header) is not dict or header != {"alg": "EdDSA", "kid": policy.key_id, "typ": TYPE}
                or type(body) is not dict or set(body) != EXPECTED or len(signature) != 64
                or body["iss"] != policy.issuer or body["aud"] != policy.audience
                or body["sub"] != owner or body["nonce"] != context.nonce
                or body["action"] != "export-ciphertext" or grant["action"] != body["action"]
                or type(body["size_bytes"]) is not int
                or any(body[key] != grant[key] for key in ("instance", "grant", "object_id", "sha256", "size_bytes"))
                or not text_matches(HEX_256, body["manifest_sha256"])
                or not hmac.compare_digest(body["manifest_sha256"], hashlib.sha256(manifest).hexdigest())
                or not all(type(body[key]) is int for key in ("iat", "nbf", "exp"))
                or not grant["issued_at"] <= body["iat"] <= body["nbf"] <= now < body["exp"] <= grant["expires_at"]
                or not context.verified_at <= body["iat"] < body["exp"] <= context.verified_at + MAX_AGE
                or not 0 < body["exp"] - body["iat"] <= MAX_AGE):
            reject()
        openssl_verify(policy.public_key, header_segment + b"." + body_segment, signature)
        return ApprovalWindow(body["nbf"], body["exp"])
    except (Denied, ValueError, KeyError, RecursionError, UnicodeError):
        reject()
