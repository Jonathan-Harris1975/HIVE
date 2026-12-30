"""Optional GnuPG runtime bootstrap. Never generate or print production keys."""

import base64
import binascii
from dataclasses import dataclass
import ctypes
import hmac
import os
from pathlib import Path
import re
import resource
import shutil
import stat
import subprocess
import sys
import tempfile
import time

# Python -I intentionally omits the script directory; admit only the
# fixed root-owned image code path, not cwd, PYTHONPATH, or a request path.
if sys.flags.isolated:
    sys.path.insert(0, "/opt/vault")

from provenance_attestation import (  # noqa: E402
    ATTEST_ENABLE, BOOT_DECRYPT_HOME, BOOT_KEY_DIR, BOOT_MARKER, BOOT_PREFIX,
    BOOT_PUBLIC_HOME, BOOT_ROOT, BOOT_SIGNER_ENABLE, BOOT_SIGNER_MATERIAL,
    KEYFILE, SIGNER_KID, SIGNER_PIN, AttestationUnavailable, signer_identity, verified_signer_key,
)
from vault import Denied, FINGERPRINT, SAFE_ENV, bounded_read, gpg, private_directory  # noqa: E402

SHM = BOOT_ROOT
PREFIX = BOOT_PREFIX
PYTHON = "/usr/local/bin/python"
ENTRY = "/opt/vault/crypto_bootstrap.py"
ENABLE = "HIVE_VAULT_GPG_BOOTSTRAP_ENABLED"
PUBLIC_EXPORT = "HIVE_VAULT_GPG_PUBLIC_EXPORT_B64"
SECRET_EXPORT = "HIVE_VAULT_GPG_SECRET_SUBKEY_EXPORT_B64"
PRIMARY = "HIVE_VAULT_GPG_PRIMARY_FINGERPRINT"
RECIPIENT = "HIVE_VAULT_ENCRYPTION_FINGERPRINT"
PUBLIC_HOME = BOOT_PUBLIC_HOME
SECRET_HOME = BOOT_DECRYPT_HOME
MARKER = BOOT_MARKER
MATERIAL = (PUBLIC_EXPORT, SECRET_EXPORT, BOOT_SIGNER_MATERIAL)
MAX_INPUT = 64 * 1024
SANDBOX_PROBE = b"hive-vault disposable keyring bootstrap probe"
# Explicitly projected crypto/owner service settings. Provider/build, browser
# signer, InstaBox and unknown environment variables are not inherited.
CRYPTO_ENV = {
    "HIVE_VAULT_CRYPTO_SERVICE_ENABLED", "HIVE_VAULT_INSTANCE", "HIVE_VAULT_CRYPTO_PRODUCER",
    "HIVE_VAULT_CRYPTO_CALLER_TOKEN", "HIVE_VAULT_CRYPTO_REQUEST_HMAC", "HIVE_VAULT_CRYPTO_RESPONSE_HMAC",
    "HIVE_VAULT_TRANSPORT_CALLER_TOKEN", "HIVE_VAULT_INGESTION_CLAIM_HOST", "HIVE_VAULT_INGESTION_CLAIM_TOKEN",
    "HIVE_VAULT_INGESTION_CF_ACCESS_ID", "HIVE_VAULT_INGESTION_CF_ACCESS_SECRET",
    ATTEST_ENABLE, SIGNER_KID, SIGNER_PIN, BOOT_SIGNER_ENABLE,
}
# This separate token must never be inherited by the legacy native client.
SAGE_ENABLE = "HIVE_VAULT_CUSTODY_SAGE_ENABLED"
SAGE_TOKEN = "HIVE_VAULT_SAGE_CUSTODY_TOKEN"
OWNER_INBOUND = "HIVE_VAULT_PRIVATE_OWNER_DELIVERY_ENABLED"
OWNER_OUTBOUND = "HIVE_VAULT_OUTBOUND_OWNER_DELIVERY_ENABLED"
OWNER_COMMON_ENV = {
    "HIVE_VAULT_EXPORT_CLAIMS_ENABLED",
    "HIVE_VAULT_OWNER_ACTOR", "HIVE_VAULT_BROWSER_APPROVAL_ISSUER", "HIVE_VAULT_BROWSER_APPROVAL_AUDIENCE",
    "HIVE_VAULT_BROWSER_APPROVAL_ORIGIN", "HIVE_VAULT_BROWSER_APPROVAL_KID", "HIVE_VAULT_BROWSER_APPROVAL_PUBLIC_KEY",
    "HIVE_VAULT_DELIVERY_EVIDENCE_HOST", "HIVE_VAULT_DELIVERY_EVIDENCE_TOKEN",
    "HIVE_VAULT_DELIVERY_EVIDENCE_ACCESS_ID", "HIVE_VAULT_DELIVERY_EVIDENCE_ACCESS_SECRET",
    "HIVE_VAULT_VERIFIED_PROVENANCE_HOST", "HIVE_VAULT_VERIFIED_PROVENANCE_TOKEN",
    "HIVE_VAULT_VERIFIED_PROVENANCE_ACCESS_ID", "HIVE_VAULT_VERIFIED_PROVENANCE_ACCESS_SECRET",
    "HIVE_VAULT_EXPORT_CALLER_TOKEN", "HIVE_VAULT_EXPORT_CLAIM_HOST",
    "HIVE_VAULT_EXPORT_ACCESS_CLIENT_ID", "HIVE_VAULT_EXPORT_ACCESS_CLIENT_SECRET",
}

# Relay credentials are projected only to the explicitly enabled owner mode.
# Keep the pre-exec GnuPG/bootstrap path independent of the web client imports.
OWNER_INBOUND_ENV = {OWNER_INBOUND, "HIVE_VAULT_OWNER_DELIVERY_CALLER_TOKEN"}
OWNER_OUTBOUND_ENV = {
    OWNER_OUTBOUND, "HIVE_VAULT_OUTBOUND_RELAY_CLIENT_TOKEN",
    "HIVE_VAULT_OUTBOUND_RELEASE_RELAY_HOST", "HIVE_VAULT_OUTBOUND_RELEASE_RELAY_ACCESS_ID",
    "HIVE_VAULT_OUTBOUND_RELEASE_RELAY_ACCESS_SECRET",
}


class BootstrapDenied(Exception):
    pass


def fail():
    raise BootstrapDenied("Private crypto keyring bootstrap unavailable")


def mount_is_ram(path, mountinfo):
    candidates = []
    for line in mountinfo.splitlines():
        before, sep, after = line.partition(" - ")
        fields, tail = before.split(), after.split()
        if not sep or len(fields) < 5 or not tail:
            continue
        mount = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[4]))
        if mount == path or mount in path.parents:
            candidates.append((len(mount.parts), mount, tail[0]))
    if not candidates:
        return False
    depth = max(row[0] for row in candidates)
    deepest = [row for row in candidates if row[0] == depth]
    return len(deepest) == 1 and deepest[0][2] == "tmpfs"


def no_visible_swap(text):
    return len(text.splitlines()) == 1 and text.split() == ["Filename", "Type", "Size", "Used", "Priority"]


def require_ram(root):
    # Inability to observe the exact live filesystem and kernel swap does
    # not mean that it is safe. Reject the launch instead.
    path = root.resolve(strict=True)
    if path != root or (root != SHM and SHM not in root.parents):
        fail()
    if not mount_is_ram(root, Path("/proc/self/mountinfo").read_text(encoding="ascii")):
        fail()
    if not no_visible_swap(Path("/proc/swaps").read_text(encoding="ascii")):
        fail()


def validate_base(shm=SHM):
    if os.geteuid() == 0 or shm != SHM:
        fail()
    require_ram(shm)
    stats = shm.lstat()
    if (not stat.S_ISDIR(stats.st_mode) or stats.st_uid != 0
            or not stats.st_mode & stat.S_ISVTX or not os.access(shm, os.W_OK | os.X_OK)):
        fail()


def transfer_material(data):
    if type(data) is not str or not data.isascii() or not 0 < len(data) <= ((MAX_INPUT + 2) // 3) * 4:
        fail()
    try:
        raw = base64.b64decode(data, validate=True)
    except (ValueError, binascii.Error):
        fail()
    if len(raw) > MAX_INPUT or not raw or base64.b64encode(raw).decode("ascii") != data:
        fail()
    return raw


@dataclass(frozen=True)
class KeyRow:
    kind: bytes
    fpr: str
    expiry: bytes
    trust: bytes
    capability: bytes
    secret_marker: bytes


def rows(raw, kinds):
    keys = []
    pending = None
    for line in raw.splitlines():
        parts = line.split(b":")
        if parts[0] in kinds:
            if pending is not None or len(parts) < 15:
                fail()
            pending = parts
        elif parts[0] == b"fpr":
            if pending is None or len(parts) < 10:
                fail()
            fp = parts[9].decode("ascii")
            if not FINGERPRINT.fullmatch(fp):
                fail()
            keys.append(KeyRow(pending[0], fp, pending[6], pending[1], pending[11], pending[14]))
            pending = None
    if pending is not None:
        fail()
    return keys


PUBLIC_TYPES = (b"pub", b"sub")
SECRET_TYPES = (b"sec", b"ssb")
OPTS = ["--with-colons", "--fixed-list-mode", "--with-fingerprint", "--with-subkey-fingerprint", "--with-secret"]


def assert_public(records, primary, recipient, now):
    if [(row.kind, row.fpr) for row in records] != [(b"pub", primary), (b"sub", recipient)]:
        fail()
    for row in records:
        if (row.trust in {b"r", b"e", b"d", b"i"} or b"D" in row.capability
                or (row.expiry and (not row.expiry.isdigit() or int(row.expiry) <= now))):
            fail()
    if records[-1].capability != b"e":
        fail()


def assert_keys(public_home, secret_home, primary, recipient, runner=gpg):
    now = int(time.time())
    assert_public(rows(runner(public_home, [*OPTS, "--list-keys"]), PUBLIC_TYPES), primary, recipient, now)
    assert_public(rows(runner(secret_home, [*OPTS, "--list-keys"]), PUBLIC_TYPES), primary, recipient, now)
    if rows(runner(public_home, [*OPTS, "--list-secret-keys"]), SECRET_TYPES):
        fail()
    actual = rows(runner(secret_home, [*OPTS, "--list-secret-keys"]), SECRET_TYPES)
    # Require a stub primary, and exactly the approved local decryption
    # subkey. Do not accept a full secret-key export or card placeholder.
    if [(r.kind, r.fpr, r.secret_marker) for r in actual] != [
        (b"sec", primary, b"#"), (b"ssb", recipient, b"+"),
    ]:
        fail()
    encrypted = runner(public_home, ["--trust-model", "always", "--set-filename", "",
                                     "--compress-algo", "none", "--recipient", recipient + "!",
                                     "--output", "-", "--encrypt"], SANDBOX_PROBE)
    checked = runner(secret_home, ["--max-output", str(len(SANDBOX_PROBE)), "--output", "-", "--decrypt"], encrypted)
    if not hmac.compare_digest(checked, SANDBOX_PROBE):
        fail()


def identities(env):
    primary = env.get(PRIMARY, "")
    recipient = env.get(RECIPIENT, "")
    if not FINGERPRINT.fullmatch(primary) or not FINGERPRINT.fullmatch(recipient) or primary == recipient:
        fail()
    return primary, recipient


def clean_env(env, pub, sec):
    eligible = CRYPTO_ENV | {PRIMARY, RECIPIENT}
    inbound, outbound = env.get(OWNER_INBOUND, "0"), env.get(OWNER_OUTBOUND, "0")
    if inbound not in {"0", "1"} or outbound not in {"0", "1"} or inbound == outbound == "1":
        fail()
    sage = env.get(SAGE_ENABLE, "0")
    if sage not in {"0", "1"}:
        fail()
    if sage == "1":
        eligible |= {SAGE_ENABLE, SAGE_TOKEN}
    lifecycle = env.get("HIVE_VAULT_LIFECYCLE_ENABLED", "0")
    durable = env.get("HIVE_VAULT_WORK_CUSTODY_ENABLED", "0")
    owner_receipts = env.get("HIVE_VAULT_OWNER_RECEIPTS_ENABLED", "0")
    if owner_receipts != "0":
        eligible.add("HIVE_VAULT_OWNER_RECEIPTS_ENABLED")
    if lifecycle != "0" or durable != "0" or owner_receipts != "0":
        # Preserve selection (including malformed flags) so runtime fails closed,
        # rather than silently starting an unguarded child after bootstrap.
        eligible |= {"HIVE_VAULT_LIFECYCLE_ENABLED", "HIVE_VAULT_LIFECYCLE_TOKEN",
                     "HIVE_VAULT_PEER_PROBE_TOKEN", "HIVE_VAULT_WORK_CUSTODY_ENABLED"}
        if durable != "0":
            eligible |= {"HIVE_VAULT_WORK_CUSTODY_TOKEN"}
        # Check segregation in the original supervisor environment before
        # filtering unprojected credentials could hide an unsafe reuse.
        for key in ("HIVE_VAULT_LIFECYCLE_TOKEN", "HIVE_VAULT_PEER_PROBE_TOKEN", "HIVE_VAULT_WORK_CUSTODY_TOKEN"):
            value = env.get(key)
            if value and any(other != key and other.endswith(("_TOKEN", "_HMAC", "_SECRET", "_API_KEY"))
                             and candidate == value for other, candidate in env.items()):
                fail()
    if inbound == "1":
        eligible |= OWNER_COMMON_ENV | OWNER_INBOUND_ENV
    elif outbound == "1":
        eligible |= OWNER_COMMON_ENV | OWNER_OUTBOUND_ENV
    filtered = {key: env[key] for key in eligible if key in env}
    # execve, not merely deleting Python environ, replaces the old
    # process image/initial environment. No arbitrary process flags.
    return {**filtered, "PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C",
            "PYTHONUNBUFFERED": "1", PUBLIC_HOME: str(pub), SECRET_HOME: str(sec), MARKER: "1"}


def cleanup(root, homes):
    for home in homes:
        try:
            subprocess.run(["/usr/bin/gpgconf", "--homedir", str(home), "--kill", "gpg-agent"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           env=SAFE_ENV, timeout=3, check=False)
        except (OSError, subprocess.SubprocessError):
            pass
    shutil.rmtree(root, ignore_errors=True)


def stage_signer(root, env, prove):
    if env.get(BOOT_SIGNER_ENABLE, "0") not in {"0", "1"}:
        fail()
    if env.get(BOOT_SIGNER_ENABLE) != "1":
        # Do not inadvertently start with a secret wired to the inactive role.
        if BOOT_SIGNER_MATERIAL in env:
            fail()
        return
    if env.get(ATTEST_ENABLE) != "1" or env.get("HIVE_VAULT_CRYPTO_SERVICE_ENABLED") != "1":
        fail()
    _, public = signer_identity(env)
    encoded = env.get(BOOT_SIGNER_MATERIAL)
    if type(encoded) is not str or len(encoded) != 64:
        fail()
    key = verified_signer_key(transfer_material(encoded), public)
    directory = root / BOOT_KEY_DIR
    directory.mkdir(mode=0o700)
    private_directory(directory)
    prove(directory)
    path = directory / KEYFILE
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o400)
    with os.fdopen(fd, "wb") as output:
        # The final pathname did not exist before the exclusive creation.
        # Check its deepest mount before writing any key bytes.
        prove(path)
        if output.write(key) != len(key):
            fail()


def verify_staged_signer(root, env, prove):
    if env.get(BOOT_SIGNER_ENABLE) != "1":
        return
    if env.get(ATTEST_ENABLE) != "1" or env.get("HIVE_VAULT_CRYPTO_SERVICE_ENABLED") != "1":
        fail()
    _, public = signer_identity(env)
    directory = private_directory(root / BOOT_KEY_DIR)
    path = directory / KEYFILE
    for item in (directory, path):
        prove(item)
    props = path.lstat()
    if props.st_mode & 0o777 != 0o400 or props.st_nlink != 1:
        fail()
    verified_signer_key(bounded_read(path, 48), public)


def prepare(env, *, stage=None, runner=gpg):
    """Create fresh private homes; stage is injected only for synthetic tests."""
    if env.get(ENABLE) != "1":
        fail()
    primary, recipient = identities(env)
    if stage is None:
        validate_base()
        root = Path(tempfile.mkdtemp(prefix=PREFIX, dir=SHM))
        prove = require_ram
    else:
        root, prove = stage()
    homes = []
    try:
        private_directory(root)
        prove(root)
        for name in ("public", "decrypt"):
            path = root / name
            path.mkdir(mode=0o700)
            homes.append(path)
            private_directory(path)
            prove(path)
        public, secret = homes
        runner(public, ["--import"], transfer_material(env.get(PUBLIC_EXPORT)))
        runner(secret, ["--import"], transfer_material(env.get(SECRET_EXPORT)))
        assert_keys(public, secret, primary, recipient, runner=runner)
        stage_signer(root, env, prove)
        return root, tuple(homes), clean_env(env, public, secret)
    except (OSError, Denied, BootstrapDenied, AttestationUnavailable, ValueError, KeyError, subprocess.SubprocessError):
        cleanup(root, homes)
        fail()


def serve(env):
    if env.get(MARKER) != "1" or any(key in env for key in MATERIAL):
        fail()
    validate_base()
    pub, sec = private_directory(Path(env[PUBLIC_HOME])), private_directory(Path(env[SECRET_HOME]))
    common = pub.parent
    if (common != sec.parent or common.parent != SHM or not common.name.startswith(PREFIX)
            or pub.name != "public" or sec.name != "decrypt"):
        fail()
    private_directory(common)
    for filesystem in (common, pub, sec):
        require_ram(filesystem)
    try:
        assert_keys(pub, sec, *identities(env))
        verify_staged_signer(common, env, require_ram)
        if env.get(OWNER_OUTBOUND) == "1":
            from owner_outbound import configured
            if configured(env) is None:
                # A requested but unusable outbound mode must not look healthy.
                fail()
        import uvicorn
        uvicorn.run("private_app:app", app_dir="/opt/vault", host="0.0.0.0", port=8000, http="h11",
                    h11_max_incomplete_event_size=8192, workers=1, ws="none", proxy_headers=False,
                    access_log=False, limit_concurrency=8, timeout_keep_alive=2)
    finally:
        # Only the exact fresh, verified tmpfs paths created above qualify for cleanup.
        cleanup(common, (pub, sec))


def main():
    os.umask(0o077)
    try:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        # Linux exec of an ordinary image resets dumpability; set it both
        # before inspecting the secret environment and in the fresh image.
        if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) != 0:
            fail()
        if sys.argv[1:] == ["--serve"]:
            serve(os.environ)
            return 0
        if sys.argv[1:]:
            fail()
        root, homes, serving_env = prepare(os.environ)
        try:
            os.execve(PYTHON, [PYTHON, "-I", "-B", ENTRY, "--serve"], serving_env)
        except OSError:
            cleanup(root, homes)
            fail()
    except (BootstrapDenied, OSError, Denied, AttestationUnavailable, KeyError, ValueError, subprocess.SubprocessError):
        print("Private crypto keyring bootstrap unavailable", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
