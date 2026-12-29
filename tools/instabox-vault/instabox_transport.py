"""Private ciphertext custody between an isolated runner and one InstaBox VM."""

import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import resource
import stat
import subprocess
import sys
import tempfile
import time

MAX_BYTES = 33 * 1024 * 1024
OPERATION_SECONDS = 175
STATUS_SECONDS = 15
WAKE_SECONDS = 50
REMOTE = "/data/home/.hive-gpg-vault"
CLI = "/opt/instabox/0.8.837/instabox"
REMOTE_PUT = """
import hashlib, os, stat, sys, tempfile
from pathlib import Path
root, obj, sha, size = sys.argv[1:]
assert len(obj) == 36 and obj.endswith('.gpg')
root = Path(root)
os.umask(0o077)
root.mkdir(mode=0o700, exist_ok=True)
st = root.lstat()
assert stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid() and st.st_mode & 0o077 == 0
assert root.resolve() == root
size = int(size)
assert 0 < size <= 33 * 1024 * 1024
data = sys.stdin.buffer.read(size + 1)
assert len(data) == size and hashlib.sha256(data).hexdigest() == sha
fd, tmp = tempfile.mkstemp(dir=root)
try:
    with os.fdopen(fd, 'wb') as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.link(tmp, root / obj, follow_symlinks=False)
    except FileExistsError:
        fd = os.open(root / obj, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as f:
            st = os.fstat(f.fileno())
            assert stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid() and st.st_mode & 0o077 == 0
            assert f.read(size + 1) == data
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
finally:
    os.unlink(tmp)
print('stored')
"""


def require(condition):
    if not condition:
        raise ValueError("custody request denied")


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def private_directory(root):
    info = root.lstat()
    require(root.is_absolute() and root.resolve() == root and stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.geteuid() and not info.st_mode & 0o077)
    return root


def checked_read(path, size, expected):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        require(stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid()
                and st.st_size == size and not st.st_mode & 0o077)
        data = f.read(size + 1)
    require(len(data) == size and hmac.compare_digest(hashlib.sha256(data).hexdigest(), expected))
    # Accept only the public-key OpenPGP packet format used by our GnuPG seal
    # operation. This is a format guard, not authentication or decryption.
    require(data[0] in (0x84, 0x85, 0x86, 0xC1))
    return data


def reject_duplicate(pairs):
    result = {}
    for name, value in pairs:
        require(name not in result)
        result[name] = value
    return result


def receipt(raw):
    doc = json.loads(raw, object_pairs_hook=reject_duplicate)
    require(isinstance(doc, dict) and doc.keys() == {"object_id", "sha256", "size_bytes"})
    id_, sha, size = doc["object_id"], doc["sha256"], doc["size_bytes"]
    require(matches(r"[a-f0-9]{32}", id_) and matches(r"[a-f0-9]{64}", sha)
            and type(size) is int and 0 < size <= MAX_BYTES)
    return id_, sha, size


def free_machine(machine, invoke):
    raw = invoke(["get", machine, "--json"])
    require(type(raw) is bytes and 0 < len(raw) <= 4096)
    doc = json.loads(raw, object_pairs_hook=reject_duplicate)
    require(type(doc) is dict and doc.get("id") == machine and doc.get("free") is True)
    return doc


def ensure_ready(machine, invoke):
    # The pinned provider CLI's wake operation only resumes a sandbox that
    # auto-paused itself. It must not override an operator pause, restart,
    # create, upgrade, change limits, or keep an idle machine online.
    machine_state = free_machine(machine, invoke)
    # The current provider API reports a naturally idle-paused free
    # sandbox as state=suspended, desiredState=suspended. The CLI calls
    # both dispositions "paused" in its user interface. Accept only a
    # matching known idle/paused pair; wake itself enforces the provider's
    # distinction between automatic suspension and a manual stop/pause.
    state, desired = machine_state.get("state"), machine_state.get("desiredState")
    if state == desired and state in ("paused", "suspended"):
        invoke(["wake", machine])
        machine_state = free_machine(machine, invoke)
    require(machine_state.get("state") == "running" and machine_state.get("desiredState") == "running")


def run(direction, root, machine, raw, invoke):
    require(matches(r"m_[a-z0-9]{16,50}", machine))
    id_, sha, size = receipt(raw)
    root = private_directory(root)
    file = id_ + ".gpg"
    target = root / file
    if direction == "store":
        data = checked_read(target, size, sha)
        ensure_ready(machine, invoke)
        ok = invoke(["exec", machine, "--timeout", "60", "--stdin", "--",
                     "python3", "-I", "-B", "-c", REMOTE_PUT, REMOTE, file, sha, str(size)], data)
        require(ok.strip() == b"stored")
    else:
        require(direction == "restore-internal")
        ensure_ready(machine, invoke)
        with tempfile.TemporaryDirectory(prefix=".restore-", dir=root) as tmp:
            stage = Path(tmp) / file
            invoke(["cp", f"{machine}:{REMOTE}/{file}", str(stage)])
            # The official CLI may preserve a remote file's permissions. Validate
            # the exact downloaded bytes and fail closed rather than widening access.
            checked_read(stage, size, sha)
            try:
                os.link(stage, target, follow_symlinks=False)
            except FileExistsError:
                checked_read(target, size, sha)
            fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    return {"status": "stored" if direction == "store" else "restored_internal",
            "object_id": id_, "sha256": sha, "size_bytes": size}


def main():
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("direction", choices=["store", "restore-internal"])
    ns = p.parse_args()
    try:
        require(os.geteuid() != 0 and os.environ.get("HIVE_INSTABOX_TRANSPORT_ENABLED") == "1")
        key = os.environ.get("INSTABOX_API_KEY", "")
        require(key.startswith("ibk_") and not any(c.isspace() for c in key))
        state = private_directory(Path(os.environ["HIVE_INSTABOX_TRANSPORT_HOME"]))
        env = {"PATH": "/usr/bin:/bin", "HOME": str(state), "XDG_CONFIG_HOME": str(state),
               "LANG": "C", "INSTABOX_NO_UPDATE_CHECK": "1", "INSTABOX_NO_TELEMETRY": "1",
               "INSTABOX_API_KEY": key,
               "INSTABOX_API_URL": "https://api.instabox.sh"}

        # The child inherits the per-file cap, including its staging and
        # console-output files. A remote size mismatch cannot create a larger
        # local file before the post-copy receipt check.
        file_limit, _ = resource.getrlimit(resource.RLIMIT_FSIZE)
        cap = MAX_BYTES if file_limit == resource.RLIM_INFINITY else min(file_limit, MAX_BYTES)
        resource.setrlimit(resource.RLIMIT_FSIZE, (cap, cap))

        deadline = time.monotonic() + OPERATION_SECONDS

        def invoke(args, data=None):
            remaining = deadline - time.monotonic()
            require(remaining > 0)
            ceiling = {"get": STATUS_SECONDS, "wake": WAKE_SECONDS}.get(args[0], OPERATION_SECONDS)
            with tempfile.TemporaryFile(dir=state) as capture:
                subprocess.run([CLI, *args], input=data,
                               stdin=subprocess.DEVNULL if data is None else None,
                               stdout=capture, stderr=subprocess.DEVNULL,
                               timeout=min(remaining, ceiling), env=env, check=True)
                capture.seek(0)
                report = capture.read(4097)
                require(len(report) <= 4096)
                return report

        # Only the signed-off runner service sets spool and machine. Neither is
        # provided via request data; neither API credential nor object bytes are logged.
        raw = sys.stdin.buffer.read(2049)
        require(len(raw) <= 2048)
        print(json.dumps(run(ns.direction, Path(os.environ["HIVE_INSTABOX_CIPHERTEXT_SPOOL"]),
                             os.environ["HIVE_INSTABOX_MACHINE"], raw, invoke), sort_keys=True))
        return 0
    except (OSError, TypeError, ValueError, KeyError, RecursionError, subprocess.SubprocessError):
        print("InstaBox ciphertext custody unavailable or denied", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
