"""Optional, purpose-specific attestation of verified ciphertext custody."""

import base64
from contextlib import ExitStack
from dataclasses import dataclass
import hmac
import os
from pathlib import Path
import re
import subprocess

from browser_approval import ED25519_SPKI, KID
from custody_client import CustodyUnavailable, fields
from ingestion_claims import ID, MAX_CIPHERTEXT, json_bytes
from vault import Denied, bounded_read, private_directory

ISSUER = "hive-vault-private-crypto"
AUDIENCE = "hive-vault-verified-provenance"
TYPE = "hive-vault-provenance+jwt"
STATUS = "sealed_stored_restored"
TTL = 90
ROOT = Path("/dev/shm/hive-vault-provenance")
KEYFILE = "signer.pkcs8.der"
BOOT_SIGNER_ENABLE = "HIVE_VAULT_PROVENANCE_SIGNER_BOOTSTRAP_ENABLED"
BOOT_SIGNER_MATERIAL = "HIVE_VAULT_PROVENANCE_SIGNER_PKCS8_B64"
ATTEST_ENABLE = "HIVE_VAULT_PROVENANCE_ATTESTATION_ENABLED"
SIGNER_KID = "HIVE_VAULT_PROVENANCE_KEY_ID"
SIGNER_PIN = "HIVE_VAULT_PROVENANCE_PUBLIC_KEY"
BOOT_ROOT = Path("/dev/shm")
BOOT_PREFIX = "hive-vault-crypto-"
BOOT_KEY_DIR = "provenance"
BOOT_MARKER = "HIVE_VAULT_BOOTSTRAPPED"
BOOT_PUBLIC_HOME = "HIVE_VAULT_ENCRYPTION_KEYRING"
BOOT_DECRYPT_HOME = "HIVE_VAULT_DECRYPTION_KEYRING"
OWNER_PIN = "HIVE_VAULT_BROWSER_APPROVAL_PUBLIC_KEY"
RAW_PUBLIC = re.compile(r"[0-9a-f]{64}")
PKCS8 = bytes.fromhex("302e020100300506032b657004220420")
GPG_OPENSSL_ENV = {"LANG": "C", "LC_ALL": "C", "PATH": "/usr/bin:/bin"}


class AttestationUnavailable(Exception):
    pass


def unavailable():
    raise AttestationUnavailable("Ciphertext provenance attestation unavailable")


def b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=")


def openssl_with_memory(key, message=None):
    """Do not use a shell, paths supplied via requests, key args or disk temp files."""
    try:
        with ExitStack() as stack:
            fd = os.memfd_create("hive-vault-provenance-key", flags=os.MFD_CLOEXEC)
            stack.callback(os.close, fd)
            if os.write(fd, key) != len(key):
                unavailable()
            os.lseek(fd, 0, os.SEEK_SET)
            args = ["pkey", "-inform", "DER", "-in", f"/proc/self/fd/{fd}", "-pubout", "-outform", "DER"]
            fds = [fd]
            if message is not None:
                fd_message = os.memfd_create("hive-vault-provenance-claims", flags=os.MFD_CLOEXEC)
                stack.callback(os.close, fd_message)
                if os.write(fd_message, message) != len(message):
                    unavailable()
                os.lseek(fd_message, 0, os.SEEK_SET)
                args = ["pkeyutl", "-sign", "-rawin", "-keyform", "DER", "-inkey", f"/proc/self/fd/{fd}",
                        "-in", f"/proc/self/fd/{fd_message}"]
                fds.append(fd_message)
            result = subprocess.run(["/usr/bin/openssl", *args], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=GPG_OPENSSL_ENV,
                                    pass_fds=tuple(fds), timeout=5, check=False)
            if result.returncode:
                unavailable()
            return result.stdout
    except (AttributeError, OSError, subprocess.SubprocessError):
        unavailable()


def on_tmpfs(path, mountinfo):
    """Require root itself and its key to be on the expected deepest tmpfs mount."""
    candidates = []
    for line in mountinfo.splitlines():
        before, delimiter, after = line.partition(" - ")
        fields = before.split()
        tail = after.split()
        if not delimiter or len(fields) < 5 or not tail:
            continue
        mount = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[4]))
        if mount == path or mount in path.parents:
            candidates.append((len(mount.parts), mount, tail[0]))
    if not candidates:
        return False
    depth = max(entry[0] for entry in candidates)
    deepest = [entry for entry in candidates if entry[0] == depth]
    return len(deepest) == 1 and deepest[0][2] == "tmpfs"


@dataclass(frozen=True, repr=False)
class Attestor:
    private_der: bytes
    instance: str
    producer: str
    key_id: str

    def attest(self, receipt, now):
        try:
            if (type(receipt) is not dict or receipt.get("status") != STATUS
                    or type(now) is not int or not 0 < now < 10**11):
                unavailable()
            sealed = dict(receipt)
            del sealed["status"]
            obj, sha, size = fields(sealed)
            if not ID.fullmatch(obj) or size > MAX_CIPHERTEXT:
                unavailable()
            claims = {"iss": ISSUER, "aud": AUDIENCE, "instance": self.instance, "producer": self.producer,
                      "object_id": obj, "sha256": sha, "size_bytes": size, "status": STATUS,
                      "iat": now, "exp": now + TTL}
            header = {"alg": "EdDSA", "kid": self.key_id, "typ": TYPE}
            material = b64(json_bytes(header)) + b"." + b64(json_bytes(claims))
            signature = openssl_with_memory(self.private_der, material)
            if len(signature) != 64:
                unavailable()
            return (material + b"." + b64(signature)).decode("ascii")
        except (CustodyUnavailable, ValueError, TypeError, KeyError):
            unavailable()


def signer_identity(env):
    kid = env.get(SIGNER_KID)
    public = env.get(SIGNER_PIN)
    owner_pin = env.get(OWNER_PIN)
    if (type(kid) is not str or not KID.fullmatch(kid)
            or type(public) is not str or not RAW_PUBLIC.fullmatch(public)
            or (type(owner_pin) is str and public == owner_pin.lower())):
        unavailable()
    return kid, public


def verified_signer_key(key, public):
    # Raw key identity must be exact. DER with extra/alternate structures,
    # PEM, encrypted bytes or another algorithm cannot reach signer use.
    if (type(key) is not bytes or len(key) != 48 or not key.startswith(PKCS8)
            or type(public) is not str or not RAW_PUBLIC.fullmatch(public)
            or not hmac.compare_digest(openssl_with_memory(key), ED25519_SPKI + bytes.fromhex(public))):
        unavailable()
    return key


def signer_directory(env):
    if env.get(BOOT_SIGNER_ENABLE, "0") not in {"0", "1"}:
        unavailable()
    if env.get(BOOT_SIGNER_ENABLE) != "1":
        return ROOT
    if env.get(BOOT_MARKER) != "1" or BOOT_SIGNER_MATERIAL in env:
        unavailable()
    public, decrypt = Path(env[BOOT_PUBLIC_HOME]), Path(env[BOOT_DECRYPT_HOME])
    common = public.parent
    if (common != decrypt.parent or common.parent != BOOT_ROOT or not common.name.startswith(BOOT_PREFIX)
            or public.name != "public" or decrypt.name != "decrypt"):
        unavailable()
    private_directory(common)
    return common / BOOT_KEY_DIR


def enrolled_attestor(env, *, instance, producer):
    """Only a pre-provisioned, reviewed private RAM-backed custody handoff."""
    try:
        kid, public = signer_identity(env)
        if not ID.fullmatch(instance):
            unavailable()
        root = private_directory(signer_directory(env))
        path = root / KEYFILE
        mountinfo = Path("/proc/self/mountinfo").read_text(encoding="ascii")
        if not on_tmpfs(root, mountinfo) or not on_tmpfs(path, mountinfo):
            unavailable()
        if env.get(BOOT_SIGNER_ENABLE) == "1":
            entry = path.lstat()
            if entry.st_nlink != 1 or entry.st_mode & 0o777 != 0o400:
                unavailable()
        key = verified_signer_key(bounded_read(path, 48), public)
        return Attestor(key, instance, producer, kid)
    except (Denied, OSError, KeyError, ValueError, TypeError):
        unavailable()
