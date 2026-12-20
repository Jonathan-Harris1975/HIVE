"""Opt-in private transport connector. No network-facing supervisor route."""
import ctypes
import fcntl
import os
import re
import select
import signal
import stat
import subprocess
import sys
import time

SELF = "/opt/vault/release_tunnel_supervisor.py"
SET_PRIV = "/usr/bin/setpriv"
CF = "/opt/vault-tunnel/cloudflared"
TRANSPORT = 10001
CONNECTOR = 10002
MONITOR = 10003
TOKEN_ROOT = "/dev/shm"
TOKEN_NAME = "hive-vault-owner-release.token"
BASE = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONUNBUFFERED": "1"}
TRANSPORT_SETTINGS = (
    "HIVE_INSTABOX_TRANSPORT_ENABLED", "HIVE_VAULT_TRANSPORT_CALLER_TOKEN", "INSTABOX_API_KEY",
    "HIVE_INSTABOX_MACHINE", "HIVE_VAULT_TRANSPORT_SERVICE_SPOOL", "HIVE_INSTABOX_TRANSPORT_HOME",
)
APP = (
    "/usr/local/bin/python", "-I", "-B", "-m", "uvicorn", "--app-dir", "/opt/vault", "--http", "h11",
    "--h11-max-incomplete-event-size", "8192", "--host", "0.0.0.0", "--port", "8000", "--workers", "1",
    "--ws", "none", "--no-proxy-headers", "--no-access-log", "--limit-concurrency", "8",
    "--timeout-keep-alive", "2", "transport_service:app",
)

# Linux cred/namespace boundaries; no SUID executable, file capabilities,
# ambient capabilities, capability regain, or privileged container flag.
def verify_identity(uid):
    fields = dict(line.split(":", 1) for line in open("/proc/self/status", encoding="ascii") if ":" in line)
    if os.getresuid() != (uid, uid, uid) or os.getresgid() != (uid, uid, uid) or os.getgroups():
        raise RuntimeError("vault role identity unavailable")
    if any(int(fields[k], 16) for k in ("CapEff", "CapPrm", "CapInh", "CapBnd", "CapAmb")) or fields["NoNewPrivs"].strip() != "1":
        raise RuntimeError("vault role capability bounds unavailable")


def role_command(uid, args):
    if uid not in (TRANSPORT, CONNECTOR, MONITOR):
        raise ValueError("invalid vault role")
    return [
        SET_PRIV, "--reuid", str(uid), "--regid", str(uid), "--clear-groups",
        "--inh-caps=-all", "--ambient-caps=-all", "--bounding-set=-all", "--no-new-privs", "--",
        *args,
    ]


def app_env(source):
    return BASE | {name: source[name] for name in TRANSPORT_SETTINGS if name in source}


def connector_command(token_fd):
    if not isinstance(token_fd, int) or token_fd < 3:
        raise ValueError("invalid vault connector descriptor")
    return [
        CF, "tunnel", "--no-autoupdate", "--protocol", "quic", "--metrics", "127.0.0.1:20241",
        "--loglevel", "error", "--grace-period", "12s", "run", "--token-file", f"/proc/self/fd/{token_fd}",
    ]


def checked_tmpfs(directory):
    # Exact mount, no subordinate bind overlays; accept no disk-file fallback.
    with open("/proc/self/mountinfo", encoding="ascii") as file:
        records = [ln.rstrip().split(" ") for ln in file]
    return any(r[4] == directory and r[r.index("-") + 1] == "tmpfs" for r in records) and not any(
        r[4].startswith(directory + "/") for r in records
    )


def read_token():
    if not checked_tmpfs(TOKEN_ROOT):
        raise RuntimeError("vault connector runtime storage unavailable")
    root = os.open(TOKEN_ROOT, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    supplied = -1
    output = -1
    secret = bytearray(8193)
    try:
        supplied = os.open(TOKEN_NAME, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=root)
        info = os.fstat(supplied)
        if (
            not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_gid != 0 or
            stat.S_IMODE(info.st_mode) != 0o400 or info.st_nlink != 1 or info.st_dev != os.fstat(root).st_dev or
            not 32 <= info.st_size <= 8192
        ):
            raise RuntimeError("vault connector runtime credential unavailable")
        size = os.readv(supplied, [secret])
        trimmed = size - 1 if size > 0 and secret[size - 1] == 10 else size
        view = memoryview(secret)[:trimmed]
        if size != info.st_size or not re.fullmatch(rb"[A-Za-z0-9_+/=-]{32,8192}", view):
            raise RuntimeError("vault connector runtime credential unavailable")
        output = os.memfd_create("vault-release-tunnel", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        if os.write(output, view) != trimmed:
            raise RuntimeError("vault connector credential copy unavailable")
        os.fchmod(output, 0o400)
        os.fchown(output, CONNECTOR, CONNECTOR)
        os.lseek(output, 0, os.SEEK_SET)
        fcntl.fcntl(output, fcntl.F_ADD_SEALS, fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL)
        # This is our ephemeral injected copy, not the external provider Secret.
        # Refuse an independently replaced pathname; no disk fallback.
        present = os.stat(TOKEN_NAME, dir_fd=root, follow_symlinks=False)
        if (present.st_dev, present.st_ino) != (info.st_dev, info.st_ino):
            raise RuntimeError("vault connector runtime credential changed")
        os.unlink(TOKEN_NAME, dir_fd=root)
        result, output = output, -1
        return result
    finally:
        secret[:] = b"\0" * len(secret)
        if supplied >= 0:
            os.close(supplied)
        if output >= 0:
            os.close(output)
        os.close(root)


def drain(child):
    if child.poll() is not None:
        return
    try:
        os.killpg(child.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        child.wait(timeout=15)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait(timeout=2)


def control_ready(fd, timeout):
    return bool(select.select([fd], [], [], timeout)[0])


def wrap(uid, control, token_fd=None):
    verify_identity(uid)
    expected = set(BASE) | (set(TRANSPORT_SETTINGS) if uid == TRANSPORT else set())
    if set(os.environ) - expected:
        raise RuntimeError("vault role environment unavailable")
    if uid == CONNECTOR:
        if token_fd is None:
            raise RuntimeError("vault role credential unavailable")
        cmd = connector_command(token_fd)
    elif uid == TRANSPORT and token_fd is None:
        cmd = APP
    else:
        raise RuntimeError("vault role unavailable")
    delay = 2
    while not control_ready(control, 0):
        redacted = subprocess.DEVNULL if uid == CONNECTOR else None
        child = subprocess.Popen(
            cmd, env=dict(os.environ), pass_fds=() if token_fd is None else (token_fd,),
            close_fds=True, start_new_session=True, stdout=redacted, stderr=redacted,
        )
        started = time.monotonic()
        try:
            while child.poll() is None:
                if control_ready(control, 0.25):
                    return 0
        finally:
            drain(child)
        if uid == TRANSPORT:
            return 1
        # Reconnect machinery only, never retries an owner release or custody.
        if time.monotonic() - started > 60:
            delay = 2
        if control_ready(control, delay):
            return 0
        delay = min(delay * 2, 60)
    return 0


def start_role(uid, env, token_fd=None):
    read_fd, write_fd = os.pipe2(os.O_CLOEXEC)
    args = ["/usr/local/bin/python", "-I", "-B", SELF, "--role", str(uid), str(read_fd)]
    if token_fd is not None:
        args.append(str(token_fd))
    try:
        child = subprocess.Popen(
            role_command(uid, args), env=env, close_fds=True,
            pass_fds=(read_fd,) if token_fd is None else (read_fd, token_fd),
        )
        return child, write_fd
    except BaseException:
        os.close(write_fd)
        raise
    finally:
        os.close(read_fd)


def drop_monitor():
    libc = ctypes.CDLL(None, use_errno=True)
    prctl = libc.prctl
    # Drop capability bounding set before giving up CAP_SETPCAP/SETUID/GID;
    # all loss is irreversible after dropping all three real/effective/saved IDs.
    with open("/proc/sys/kernel/cap_last_cap", encoding="ascii") as file:
        n = int(file.read())
    if not 8 <= n <= 63:
        raise RuntimeError("vault supervisor capability bounds unavailable")
    for cap in range(n + 1):
        if prctl(24, cap, 0, 0, 0):  # PR_CAPBSET_DROP
            raise RuntimeError("vault supervisor capability bounds unavailable")
    if prctl(38, 1, 0, 0, 0):  # PR_SET_NO_NEW_PRIVS
        raise RuntimeError("vault supervisor capability bounds unavailable")
    os.setgroups([])
    os.setresgid(MONITOR, MONITOR, MONITOR)
    os.setresuid(MONITOR, MONITOR, MONITOR)
    if prctl(4, 0, 0, 0, 0):  # PR_SET_DUMPABLE
        raise RuntimeError("vault supervisor cannot protect its startup memory")
    verify_identity(MONITOR)


def run():
    if os.geteuid() != 0 or os.environ.get("KOYEB_PRIVILEGED", "").lower() == "true":
        raise RuntimeError("vault supervisor expected unprivileged platform container with startup user")
    enabled = os.environ.get("HIVE_VAULT_RELEASE_TUNNEL_ENABLED") == "1"
    env = app_env(os.environ)
    if not enabled:
        command = role_command(TRANSPORT, APP)
        os.execve(command[0], command, env)
    # Root bootstrap checks and token isolation occur before starting children.
    # Invalid/unsupported connector setup must not publish a listening route.
    try:
        token_fd = read_token()
    except (OSError, RuntimeError, ValueError):
        # Stock ciphertext custody is independent of browser export.
        # A broken connector prerequisite does not make a transport route public.
        print("Private release tunnel disabled: runtime prerequisite unavailable", file=sys.stderr)
        command = role_command(TRANSPORT, APP)
        os.execve(command[0], command, env)
    launched = []
    stopped = False
    def stop(_sig, _frame):
        nonlocal stopped
        stopped = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        launched.append(start_role(TRANSPORT, env))
        launched.append(start_role(CONNECTOR, BASE, token_fd))
        env.clear()
        os.environ.clear()
        os.close(token_fd)
        token_fd = -1
        drop_monitor()
        while not stopped and launched[0][0].poll() is None:
            # Keep completed connector role reaped, without interrupting private custody.
            launched[1][0].poll()
            time.sleep(0.25)
        return 0 if stopped else 1
    finally:
        if token_fd >= 0:
            os.close(token_fd)
        for _, control in launched:
            os.close(control)
        for child, _ in launched:
            try:
                child.wait(timeout=19)
            except subprocess.TimeoutExpired:
                # The platform terminates remaining descendants at stop; this
                # non-root monitor has no authority to signal peer UID wrappers.
                pass


def main():
    try:
        if sys.argv[1:2] == ["--role"] and len(sys.argv) in (4, 5):
            return wrap(int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]) if len(sys.argv) == 5 else None)
        if len(sys.argv) == 1:
            return run()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        print("Private vault startup unavailable", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
