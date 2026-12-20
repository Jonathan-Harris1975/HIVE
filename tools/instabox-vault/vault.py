"""Local operator runner. No network credentials, plaintext export, or web routes."""

import argparse
import hashlib
import json
import os
import re
import resource
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

GPG = "/usr/bin/gpg"
SAFE_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C"}
MAX_CLEAR = 32 * 1024 * 1024
MAX_SEALED = MAX_CLEAR + 1024 * 1024
MAX_APPROVAL_AGE = 600
OBJECT_ID = re.compile(r"[a-f0-9]{32}")
FINGERPRINT = re.compile(r"(?:[A-F0-9]{40}|[A-F0-9]{64})")
DIGEST = re.compile(r"[a-f0-9]{64}")


class Denied(Exception):
    """Static public reason. Never include paths, GnuPG diagnostics or secrets."""


def check_name(regex, value):
    if not isinstance(value, str) or regex.fullmatch(value) is None:
        raise Denied("invalid identifier")
    return value


def private_directory(path):
    if path is None or not path.is_absolute():
        raise Denied("private directory required")
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & 0o077 or path.resolve() != path):
        raise Denied("unsafe private directory")
    return path


def bounded_read(path, limit, *, private=True):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_size > limit
                or (private and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
            raise Denied("unsafe or oversized file")
        data = source.read(limit + 1)
        if len(data) > limit:
            raise Denied("unsafe or oversized file")
        return data


def sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(path, data):
    # Link a complete private file into place; never overwrite a previous object.
    fd, staged = tempfile.mkstemp(dir=path.parent, prefix=".stage-")
    try:
        with os.fdopen(fd, "wb") as sink:
            sink.write(data)
            sink.flush()
            os.fsync(sink.fileno())
        os.link(staged, path, follow_symlinks=False)
        sync_dir(path.parent)
    finally:
        os.unlink(staged)


def gpg(keyring, args, data=None, *, output=subprocess.PIPE):
    home = private_directory(keyring)
    result = subprocess.run(
        [GPG, "--no-options", "--homedir", str(home), "--batch", "--no-tty",
         "--no-auto-key-retrieve", "--no-auto-key-import", "--auto-key-locate", "clear",
         "--pinentry-mode", "error", *args],
        input=data, stdin=subprocess.DEVNULL if data is None else None,
        stdout=output, stderr=subprocess.DEVNULL,
        timeout=60, env=SAFE_ENV, check=False,
    )
    if result.returncode:
        raise Denied("GnuPG operation failed")
    return result.stdout


def strict_json(data):
    def unique(pairs):
        typed = {}
        for key, value in pairs:
            if key in typed:
                raise Denied("duplicate approval field")
            typed[key] = value
        return typed

    return json.loads(data.decode("utf-8"), object_pairs_hook=unique)


def descriptor(data, object_id):
    if not data:
        raise Denied("empty ciphertext")
    return {"object_id": object_id, "sha256": hashlib.sha256(data).hexdigest(),
            "size_bytes": len(data)}


def verify_owner(approvals_directory, owner_keyring, owner_fingerprint, request, signature):
    check_name(FINGERPRINT, owner_fingerprint)
    # Copy exact bounded byte snapshots, so signature validation and JSON parsing
    # never see different files after a rename or concurrent update.
    with tempfile.TemporaryDirectory(prefix=".approval-", dir=approvals_directory) as temp:
        raw = Path(temp) / "request"
        sig = Path(temp) / "signature"
        raw.write_bytes(request)
        sig.write_bytes(signature)
        status = gpg(owner_keyring, ["--status-fd", "1", "--verify", str(sig), str(raw)])
    markers = [line.split() for line in status.splitlines() if line.startswith(b"[GNUPG:] ")]
    valid = [m for m in markers if len(m) > 2 and m[1] == b"VALIDSIG"]
    forbidden = {b"EXPSIG", b"EXPKEYSIG", b"REVKEYSIG", b"KEYEXPIRED", b"SIGEXPIRED",
                 b"BADSIG", b"ERRSIG", b"NODATA", b"NO_PUBKEY"}
    if any(m[1] in forbidden for m in markers):
        raise Denied("invalid owner approval")
    # Only binary detached signatures sign the exact request bytes. GnuPG
    # text-mode signatures allow newline canonicalisation.
    if (len(valid) != 1 or len(valid[0]) < 11 or valid[0][10] != b"00"
            or valid[0][2] != owner_fingerprint.encode("ascii")):
        raise Denied("binary owner approval required")


def approval_for(raw, expected, instance):
    permit = strict_json(raw)
    fields = {"version", "action", "instance", "grant", "issued_at", "expires_at",
              "object_id", "sha256", "size_bytes"}
    if (not isinstance(permit, dict) or permit.keys() != fields
            or type(permit["version"]) is not int or permit["version"] != 1
            or permit["action"] != "export-ciphertext" or permit["instance"] != instance):
        raise Denied("approval is out of scope")
    check_name(OBJECT_ID, permit["grant"])
    check_name(DIGEST, permit["sha256"])
    if type(permit["size_bytes"]) is not int or any(permit[k] != v for k, v in expected.items()):
        raise Denied("approval does not match ciphertext")
    issued, expires, now = permit["issued_at"], permit["expires_at"], int(time.time())
    if (type(issued) is not int or type(expires) is not int or not issued <= now < expires
            or not 1 <= expires - issued <= MAX_APPROVAL_AGE):
        raise Denied("approval expired or invalid")
    return permit


def run(args):
    role = {"seal": "seal", "verify-decryption": "verify",
            "export-request": "export", "export": "export"}[args.command]
    if (os.environ.get("HIVE_VAULT_ENABLED") != "1"
            or os.environ.get("HIVE_VAULT_ROLE") != role or os.geteuid() == 0):
        raise Denied("runner disabled, wrong role, or privileged")
    # A fixed service supervisor supplies these values, never an untrusted
    # request. Paths and the trust anchor are not accepted as command options.
    root = private_directory(Path(os.environ["HIVE_VAULT_ROOT"]))
    objects = private_directory(root / "objects")
    if args.command == "seal":
        recipient = check_name(FINGERPRINT, os.environ.get("HIVE_VAULT_ENCRYPTION_FINGERPRINT"))
        object_id = uuid.uuid4().hex
        clear = bounded_read(args.input, MAX_CLEAR)
        keyring = Path(os.environ["HIVE_VAULT_ENCRYPTION_KEYRING"])
        data = gpg(keyring, ["--trust-model", "always", "--set-filename", "",
                                "--compress-algo", "none", "--recipient", recipient + "!",
                                "--output", "-", "--encrypt"], clear)
        if not data or len(data) > MAX_SEALED:
            raise Denied("invalid ciphertext")
        publish(objects / (object_id + ".gpg"), data)
        return descriptor(data, object_id)

    object_id = check_name(OBJECT_ID, args.object_id)
    data = bounded_read(objects / (object_id + ".gpg"), MAX_SEALED)
    expected = descriptor(data, object_id)
    if args.command == "verify-decryption":
        keyring = Path(os.environ["HIVE_VAULT_DECRYPTION_KEYRING"])
        gpg(keyring, ["--max-output", str(MAX_CLEAR), "--output", "-", "--decrypt"], data,
            output=subprocess.DEVNULL)
        return {"status": "decryption_verified", **expected}

    instance = check_name(OBJECT_ID, os.environ.get("HIVE_VAULT_INSTANCE"))
    if args.command == "export-request":
        now = int(time.time())
        return {"version": 1, "action": "export-ciphertext", "instance": instance,
                "grant": uuid.uuid4().hex, "issued_at": now, "expires_at": now + MAX_APPROVAL_AGE,
                **expected}

    receipts = private_directory(root / "used")
    exports = private_directory(root / "exports")
    raw = bounded_read(args.permit, 2048)
    signature = bounded_read(args.signature, 8192)
    permit = approval_for(raw, expected, instance)
    owner_keyring = Path(os.environ["HIVE_VAULT_OWNER_PUBLIC_KEYRING"])
    owner_fingerprint = os.environ.get("HIVE_VAULT_OWNER_SIGNING_FINGERPRINT")
    verify_owner(receipts, owner_keyring, owner_fingerprint, raw, signature)
    # Recheck expiry after GPG, then durably consume before writing the ciphertext.
    approval_for(raw, expected, instance)
    publish(receipts / permit["grant"], b"consumed\n")
    name = object_id + ".gpg"
    publish(exports / name, data)
    return {"status": "ciphertext_export_staged", **expected}


def main():
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    seal = sub.add_parser("seal")
    seal.add_argument("--input", type=Path, required=True)
    verify = sub.add_parser("verify-decryption")
    verify.add_argument("--object-id", required=True)
    request = sub.add_parser("export-request")
    request.add_argument("--object-id", required=True)
    export = sub.add_parser("export")
    export.add_argument("--object-id", required=True)
    export.add_argument("--permit", type=Path, required=True)
    export.add_argument("--signature", type=Path, required=True)
    try:
        result = run(parser.parse_args())
    except Denied as problem:
        print("Denied:", str(problem), file=sys.stderr)
        return 1
    except (OSError, KeyError, ValueError, RecursionError, subprocess.SubprocessError):
        print("Denied: file, approval, or runtime operation failed", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
