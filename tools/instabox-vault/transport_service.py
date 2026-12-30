"""Private, single-caller ASGI adapter for the InstaBox ciphertext worker."""

import asyncio
from dataclasses import dataclass
import hmac
import json
import os
from pathlib import Path
import re
import resource
import signal
import sys
import tempfile

import instabox_transport as transport
from lifecycle_guard import AdmissionFence, lifecycle_path, respond

ROUTE = re.compile(rb"/v1/objects/([0-9a-f]{32})(/restore)?\Z")
TOKEN = re.compile(r"[A-Za-z0-9_-]{43,86}\Z")
BINARY = b"application/octet-stream"
MAX_RESULT = 4096
BODY_TIMEOUT = 15
ADAPTER_TIMEOUT = 185
RESPONSE_TIMEOUT = 15
PACKAGED_SPOOL = "/var/lib/vault-transport/spool"
PACKAGED_STATE = "/var/lib/vault-transport/state"


@dataclass(frozen=True, repr=False)
class Config:
    caller: bytes
    root: Path
    state: Path
    machine: str
    provider_key: str

    @classmethod
    def from_env(cls, env):
        try:
            if os.geteuid() == 0 or env.get("HIVE_INSTABOX_TRANSPORT_ENABLED") != "1":
                return None
            caller = env.get("HIVE_VAULT_TRANSPORT_CALLER_TOKEN", "")
            key = env.get("INSTABOX_API_KEY", "")
            machine = env.get("HIVE_INSTABOX_MACHINE", "")
            if not TOKEN.fullmatch(caller) or not re.fullmatch(r"ibk_[A-Za-z0-9_-]{16,200}", key):
                return None
            if not re.fullmatch(r"m_[a-z0-9]{16,50}", machine):
                return None
            root = transport.private_directory(Path(env.get("HIVE_VAULT_TRANSPORT_SERVICE_SPOOL", PACKAGED_SPOOL)))
            state = transport.private_directory(Path(env.get("HIVE_INSTABOX_TRANSPORT_HOME", PACKAGED_STATE)))
            if root == state or root in state.parents or state in root.parents:
                return None
            if not Path(transport.CLI).is_file() or not os.access(transport.CLI, os.X_OK):
                return None
            return cls(b"Bearer " + caller.encode("ascii"), root, state, machine, key)
        except (KeyError, OSError, ValueError):
            return None


class RequestDenied(Exception):
    def __init__(self, status):
        self.status = status


def parse(scope, caller):
    # Require the original, ASCII-only route, not ASGI's percent-decoded path.
    path = scope.get("raw_path", b"")
    match = ROUTE.fullmatch(path)
    if not match or scope.get("query_string") or scope.get("root_path"):
        raise RequestDenied(404)
    restore = match[2] is not None
    if scope.get("method") != ("POST" if restore else "PUT"):
        raise RequestDenied(405)
    headers = {}
    controlled = {b"authorization", b"x-vault-sha256", b"x-vault-size",
                  b"content-length", b"content-type", b"transfer-encoding",
                  b"content-encoding", b"range"}
    for name, value in scope.get("headers", ()):
        if name in controlled:
            if name in headers or len(value) > 128:
                raise RequestDenied(400)
            headers[name] = value
    if not hmac.compare_digest(headers.get(b"authorization", b""), caller):
        raise RequestDenied(401)
    if headers.keys() & {b"transfer-encoding", b"content-encoding", b"range"}:
        raise RequestDenied(400)
    sha = headers.get(b"x-vault-sha256", b"")
    size_text = headers.get(b"x-vault-size", b"")
    if not re.fullmatch(rb"[a-f0-9]{64}", sha) or not re.fullmatch(rb"[1-9][0-9]{0,7}", size_text):
        raise RequestDenied(400)
    size = int(size_text)
    if size > transport.MAX_BYTES:
        raise RequestDenied(413)
    if restore:
        if headers.get(b"content-length", b"0") != b"0" or b"content-type" in headers:
            raise RequestDenied(400)
    elif headers.get(b"content-type") != BINARY or headers.get(b"content-length") != size_text:
        raise RequestDenied(400)
    return restore, match[1].decode("ascii"), sha.decode("ascii"), size


async def body(receive, sink, size):
    received = 0
    loop_deadline = asyncio.get_running_loop().time() + BODY_TIMEOUT
    async with asyncio.timeout_at(loop_deadline):
        while True:
            event = await receive()
            if event.get("type") != "http.request":
                raise RequestDenied(400)
            chunk = event.get("body", b"")
            received += len(chunk)
            if received > size:
                raise RequestDenied(413)
            if chunk:
                sink.write(chunk)
            if not event.get("more_body", False):
                break
    if received != size:
        raise RequestDenied(400)


async def invoke_adapter(cfg, root, restore, descriptor):
    environ = {
        "PATH": "/usr/bin:/bin",
        "LANG": "C",
        "HIVE_INSTABOX_TRANSPORT_ENABLED": "1",
        "HIVE_INSTABOX_TRANSPORT_HOME": str(cfg.state),
        "HIVE_INSTABOX_CIPHERTEXT_SPOOL": str(root),
        "HIVE_INSTABOX_MACHINE": cfg.machine,
        "INSTABOX_API_KEY": cfg.provider_key,
    }
    with tempfile.TemporaryFile(dir=root) as output:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-B",
            str(Path(__file__).resolve().with_name("instabox_transport.py")),
            "restore-internal" if restore else "store",
            stdin=asyncio.subprocess.PIPE, stdout=output,
            stderr=asyncio.subprocess.DEVNULL, env=environ, start_new_session=True,
        )
        try:
            async with asyncio.timeout(ADAPTER_TIMEOUT):
                await process.communicate(descriptor)
        except BaseException:
            # Kill the process group on cancellation/timeout, including a running
            # provider CLI grandchild; no in-process retry or duplicate remote write.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.wait()
            raise
        if process.returncode != 0:
            raise ValueError("adapter failed")
        output.seek(0)
        raw = output.read(MAX_RESULT + 1)
        if not raw or len(raw) > MAX_RESULT:
            raise ValueError("invalid adapter result")
        return json.loads(raw)


async def send_response(send, status, data=b"", content_type=b"application/json", extras=()):
    await send({"type": "http.response.start", "status": status, "headers": [
        (b"content-type", content_type),
        (b"content-length", str(len(data)).encode("ascii")),
        (b"cache-control", b"no-store"),
        (b"x-content-type-options", b"nosniff"),
        *extras,
    ]})
    await send({"type": "http.response.body", "body": data})


FAIL = {
    400: b'{"error":"invalid-request"}',
    401: b'{"error":"unauthorised"}',
    404: b'{"error":"not-found"}',
    405: b'{"error":"method-not-allowed"}',
    408: b'{"error":"request-timeout"}',
    413: b'{"error":"size-limit"}',
    429: b'{"error":"busy"}',
    503: b'{"error":"transport-unavailable"}',
}


class Service:
    def __init__(self, cfg, adapter=invoke_adapter, *, fence=None):
        self.config = cfg
        self.adapter = adapter
        self.fence = fence
        self.busy = False

    async def __call__(self, scope, receive, send):
        if lifecycle_path(scope):
            if self.fence is None:
                return await respond(send, 404, {"status": "not_found"})
            return await self.fence.handle(scope, receive, send, self.config is not None)
        if scope.get("type") == "lifespan":
            while True:
                event = await receive()
                if event["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                else:
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope.get("type") != "http":
            return
        if not self.config:
            return await send_response(send, 503, FAIL[503])
        if (scope.get("raw_path") == b"/readyz" and scope.get("method") == "GET"
                and not scope.get("query_string")):
            # Indicates configured process readiness, not provider authentication
            # or vault service acceptance. No billable provider check here.
            return await send_response(send, 200, b'{"configured":true}')
        try:
            restore, obj, sha, size = parse(scope, self.config.caller)
        except RequestDenied as exc:
            return await send_response(send, exc.status, FAIL[exc.status])
        if self.busy:
            return await send_response(send, 429, FAIL[429])
        self.busy = True
        work = None
        try:
            if self.fence is not None:
                work = await self.fence.admit_async("transport")
                if work is None:
                    self.busy = False
                    return await send_response(send, 503, FAIL[503])
        except BaseException:
            self.busy = False
            raise
        terminal = None
        try:
            terminal = await self.request(restore, obj, sha, size, receive, send)
        finally:
            self.busy = False
            if self.fence is not None:
                await self.fence.settle_async(work, terminal)

    async def request(self, restore, obj, sha, size, receive, send):
        exact = {"object_id": obj, "sha256": sha, "size_bytes": size}
        descriptor = json.dumps(exact, separators=(",", ":")).encode("ascii")
        file_name = obj + ".gpg"
        step = "body"
        try:
            with tempfile.TemporaryDirectory(prefix="custody-", dir=self.config.root) as loc:
                root = Path(loc)
                stage = root / file_name
                if restore:
                    await body(receive, None, 0)
                else:
                    fd = os.open(stage, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600)
                    with os.fdopen(fd, "wb") as sink:
                        await body(receive, sink, size)
                    try:
                        transport.checked_read(stage, size, sha)
                    except (OSError, ValueError):
                        raise RequestDenied(400) from None
                step = "adapter"
                result = await self.adapter(self.config, root, restore, descriptor)
                status = "restored_internal" if restore else "stored"
                if (not isinstance(result, dict) or type(result.get("size_bytes")) is not int
                        or result != {**exact, "status": status}):
                    raise ValueError("adapter failed")
                if restore:
                    data = transport.checked_read(stage, size, sha)
                    # No filename, attachment header, or user-facing route.
                    response = (200, data, BINARY, ((b"x-vault-sha256", sha.encode("ascii")),))
                else:
                    response = (200, json.dumps(result, separators=(",", ":")).encode("ascii"))
        except RequestDenied as exc:
            response = (exc.status, FAIL[exc.status])
        except TimeoutError:
            code = 408 if step == "body" else 503
            response = (code, FAIL[code])
        except (OSError, ValueError, RecursionError):
            response = (503, FAIL[503])
        async with asyncio.timeout(RESPONSE_TIMEOUT):
            await send_response(send, *response)
        return "confirmed" if response[0] == 200 else "no_effect" if step == "body" else None


if __name__ == "transport_service":
    # Core dumps must not capture the custody credential or ciphertext.
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    app = Service(Config.from_env(os.environ), fence=AdmissionFence.from_env(os.environ, "vault-transport"))
