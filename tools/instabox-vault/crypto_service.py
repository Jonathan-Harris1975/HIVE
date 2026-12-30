"""Private GnuPG sealed-receipt operator service; no export or analysis API."""

import asyncio
from dataclasses import dataclass
import hashlib
import hmac
import os
from pathlib import Path
import re
import resource
import subprocess
import time

from custody_client import Custody, CustodyUnavailable, check_bytes
from ingestion_claims import IngestionClaims, ClaimUnavailable, ID, TOKEN, TTL, MAX_CIPHERTEXT, json_bytes
from vault import Denied, FINGERPRINT, descriptor, gpg, private_directory
from provenance_attestation import AttestationUnavailable, enrolled_attestor

ROUTE = b"/v1/seal-and-store"
BINARY = b"application/octet-stream"
MAX_INPUT = 8 * 1024 * 1024
MAX_MESSAGE = 512
KEY = re.compile(r"[0-9a-f]{64}")
PRODUCER = re.compile(r"[a-z][a-z0-9-]{1,39}")
MAX_BODY_SECONDS = 15
HEADER = {
    b"authorization", b"content-type", b"content-length", b"x-vault-producer",
    b"x-vault-job-id", b"x-vault-issued-at", b"x-vault-proof",
}
JSON = b"application/json"
FAIL = {400: b'{"status":"invalid_request"}', 401: b'{"status":"denied"}',
        404: b'{"status":"not_found"}', 408: b'{"status":"request_timeout"}',
        429: b'{"status":"busy"}', 503: b'{"status":"unavailable"}'}


class Rejected(Exception):
    def __init__(self, code):
        self.code = code


@dataclass(frozen=True)
class Gate:
    instance: str
    producer: str
    bearer: str
    request_key: bytes
    response_key: bytes

    def request_proof(self, job_id, issued_at, clear):
        meta = json_bytes({"instance": self.instance, "producer": self.producer,
                           "job_id": job_id, "issued_at": issued_at, "size_bytes": len(clear)})
        msg = b"hive-vault/private-seal/request/v1\n" + meta + b"\n" + hashlib.sha256(clear).hexdigest().encode("ascii")
        return hmac.new(self.request_key, msg, "sha256").hexdigest()

    def response_proof(self, job_id, request_proof, raw):
        msg = (b"hive-vault/private-seal/response/v1\n" + job_id.encode("ascii")
               + b"\n" + request_proof.encode("ascii") + b"\n" + raw)
        return hmac.new(self.response_key, msg, "sha256").hexdigest()


@dataclass(frozen=True)
class VaultEngine:
    public_home: Path
    secret_home: Path
    recipient: str

    def seal(self, clear):
        return gpg(self.public_home, ["--trust-model", "always", "--set-filename", "",
                                     "--compress-algo", "none", "--recipient", self.recipient + "!",
                                     "--output", "-", "--encrypt"], clear)

    def verify(self, sealed):
        gpg(self.secret_home, ["--max-output", str(MAX_INPUT), "--output", "-", "--decrypt"],
            sealed, output=subprocess.DEVNULL)


def settings(env):
    if env.get("HIVE_VAULT_CRYPTO_SERVICE_ENABLED") != "1" or os.geteuid() == 0:
        return None
    try:
        instance = env["HIVE_VAULT_INSTANCE"]
        producer = env["HIVE_VAULT_CRYPTO_PRODUCER"]
        bearer = env["HIVE_VAULT_CRYPTO_CALLER_TOKEN"]
        req = env["HIVE_VAULT_CRYPTO_REQUEST_HMAC"]
        res = env["HIVE_VAULT_CRYPTO_RESPONSE_HMAC"]
        custody_token = env["HIVE_VAULT_TRANSPORT_CALLER_TOKEN"]
        claims_token = env["HIVE_VAULT_INGESTION_CLAIM_TOKEN"]
        primary = env["HIVE_VAULT_ENCRYPTION_FINGERPRINT"]
        if (not ID.fullmatch(instance) or not PRODUCER.fullmatch(producer)
                or not TOKEN.fullmatch(bearer) or not KEY.fullmatch(req) or not KEY.fullmatch(res)
                or not FINGERPRINT.fullmatch(primary)
                or len({req, res, bearer, custody_token, claims_token}) != 5):
            return None
        pub = private_directory(Path(env["HIVE_VAULT_ENCRYPTION_KEYRING"]))
        sec = private_directory(Path(env["HIVE_VAULT_DECRYPTION_KEYRING"]))
        if pub == sec or pub in sec.parents or sec in pub.parents:
            return None
        claims = IngestionClaims(host=env["HIVE_VAULT_INGESTION_CLAIM_HOST"], token=claims_token,
                                 access_id=env["HIVE_VAULT_INGESTION_CF_ACCESS_ID"],
                                 access_secret=env["HIVE_VAULT_INGESTION_CF_ACCESS_SECRET"])
        return (Gate(instance, producer, bearer, bytes.fromhex(req), bytes.fromhex(res)),
                VaultEngine(pub, sec, primary),
                Custody.from_env(env, custody_token, distinct=(req, res, bearer, claims_token)), claims)
    except (OSError, ValueError, KeyError, Denied, CustodyUnavailable, ClaimUnavailable):
        return None


def metadata(scope, gate, clock):
    if scope.get("raw_path") != ROUTE or scope.get("query_string") or scope.get("method") != "POST":
        raise Rejected(404)
    selected = {}
    for name, value in scope.get("headers", []):
        if name in (b"transfer-encoding", b"content-encoding"):
            raise Rejected(400)
        if name in HEADER:
            if name in selected or len(value) > 128:
                raise Rejected(400)
            selected[name] = value
    if not hmac.compare_digest(selected.get(b"authorization", b""), ("Bearer " + gate.bearer).encode("ascii")):
        raise Rejected(401)
    try:
        length = selected[b"content-length"].decode("ascii")
        job = selected[b"x-vault-job-id"].decode("ascii")
        issued = selected[b"x-vault-issued-at"].decode("ascii")
        proof = selected[b"x-vault-proof"].decode("ascii")
        if (selected[b"content-type"] != BINARY or not re.fullmatch(r"[1-9][0-9]{0,6}", length)
                or int(length) > MAX_INPUT or not ID.fullmatch(job)
                or not re.fullmatch(r"[1-9][0-9]{0,10}", issued) or not KEY.fullmatch(proof)):
            raise Rejected(400)
        if selected[b"x-vault-producer"] != gate.producer.encode("ascii") or not int(issued) <= int(clock()) < int(issued) + TTL:
            raise Rejected(401)
        return int(length), job, int(issued), proof
    except (KeyError, UnicodeError):
        raise Rejected(400) from None


async def collect(receive, length):
    data = bytearray()
    async with asyncio.timeout(MAX_BODY_SECONDS):
        while True:
            event = await receive()
            if event.get("type") != "http.request":
                raise Rejected(400)
            chunk = event.get("body", b"")
            if type(chunk) is not bytes or len(data) + len(chunk) > length:
                raise Rejected(400)
            data.extend(chunk)
            if not event.get("more_body"):
                break
    if len(data) != length:
        raise Rejected(400)
    return bytes(data)


async def reply(send, status, raw, proof=None, attestation=None):
    headers = [(b"content-type", JSON), (b"content-length", str(len(raw)).encode("ascii")),
               (b"cache-control", b"no-store"), (b"x-content-type-options", b"nosniff")]
    if proof:
        headers.append((b"x-vault-receipt-proof", proof.encode("ascii")))
    if attestation:
        headers.append((b"x-vault-provenance-proof", attestation.encode("ascii")))
    async with asyncio.timeout(5):
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": raw})


class CryptoService:
    def __init__(self, config, clock=time.time, *, attestor=None, fence=None):
        self.config = config
        self.clock = clock
        self.attestor = attestor
        self.fence = fence
        self.busy = False

    @staticmethod
    def process(gate, engine, custody, claims, job, issued_at, clear):
        sealed = engine.seal(clear)
        if type(sealed) is not bytes or not 0 < len(sealed) <= MAX_CIPHERTEXT:
            raise CustodyUnavailable("Unavailable")
        receipt = descriptor(sealed, job)
        check_bytes(sealed, receipt["sha256"], receipt["size_bytes"])
        # Preserve ciphertext-only recovery provenance durably before the
        # provider mutation. A duplicate can never resubmit provider I/O.
        if claims.claim(gate.instance, job, issued_at, receipt["sha256"], receipt["size_bytes"]) is not True:
            raise ClaimUnavailable("Unavailable")
        if custody.put(receipt, sealed) != {**receipt, "status": "stored"}:
            raise CustodyUnavailable("Unavailable")
        restored = custody.restore(receipt)
        check_bytes(restored, receipt["sha256"], receipt["size_bytes"])
        if not hmac.compare_digest(sealed, restored):
            raise CustodyUnavailable("Unavailable")
        engine.verify(restored)
        return {**receipt, "status": "sealed_stored_restored"}

    def run_ingestion(self, gate, engine, custody, claims, job, issued, clear):
        result = self.process(gate, engine, custody, claims, job, issued, clear)
        attestation = self.attestor.attest(result, int(self.clock())) if self.attestor is not None else None
        return result, attestation

    def clear_inflight(self, task, work):
        if not task.cancelled():
            task.exception()  # consume exceptions after a parent request disconnects
        self.busy = False
        if self.fence is not None:
            self.fence.settle(work)

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "lifespan":
            while True:
                event = await receive()
                if event["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif event["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
            return
        if scope.get("type") != "http":
            return
        if self.config is None:
            return await reply(send, 503, FAIL[503])
        if scope.get("raw_path") == b"/readyz" and scope.get("method") == "GET" and not scope.get("query_string"):
            return await reply(send, 200, b'{"configured":true}')
        gate, engine, custody, claims = self.config
        try:
            length, job, issued, proof = metadata(scope, gate, self.clock)
        except Rejected as exc:
            return await reply(send, exc.code, FAIL[exc.code])
        if self.busy:
            return await reply(send, 429, FAIL[429])
        self.busy = True
        work = None
        try:
            if self.fence is not None:
                work = await self.fence.admit_async("seal")
                if work is None:
                    self.busy = False
                    return await reply(send, 503, FAIL[503])
        except BaseException:
            self.busy = False
            raise
        terminal = "no_effect"
        task = None
        signed = None
        attestation = None
        deferred = False
        try:
            try:
                clear = await collect(receive, length)
                if (not int(issued) <= int(self.clock()) < int(issued) + TTL
                        or not hmac.compare_digest(gate.request_proof(job, issued, clear), proof)):
                    raise Rejected(401)
                terminal = None  # provider/claim work may now have remote effects
                task = asyncio.create_task(asyncio.to_thread(
                    self.run_ingestion, gate, engine, custody, claims, job, issued, clear))
                result, attestation = await asyncio.shield(task)
                raw = json_bytes(result)
                if len(raw) > MAX_MESSAGE:
                    raise ValueError("Unavailable")
                response = 201, raw
                signed = gate.response_proof(job, proof, raw)
            except Rejected as exc:
                response = exc.code, FAIL[exc.code]
            except TimeoutError:
                code = 408 if task is None else 503
                response = code, FAIL[code]
            except (OSError, ValueError, TypeError, CustodyUnavailable, ClaimUnavailable, Denied,
                    AttestationUnavailable, subprocess.SubprocessError):
                response = 503, FAIL[503]
            finally:
                if task is not None and not task.done():
                    # A cancelled request never frees the one worker slot while its
                    # subprocess or provider operation can still have effects.
                    task.add_done_callback(lambda done: self.clear_inflight(done, work))
                    deferred = True
                else:
                    self.busy = False
            await reply(send, *response, proof=signed, attestation=attestation if signed else None)
            if response[0] == 201 and signed is not None:
                # Exact claim, store/restore/readback, verification and signed
                # response were completed; independent claim/provenance checks
                # remain separately required for global pause.
                terminal = "confirmed"
        finally:
            if self.fence is not None and not deferred:
                await self.fence.settle_async(work, terminal)


def make_app(env):
    config = settings(env)
    attestor = None
    if config is not None and env.get("HIVE_VAULT_PROVENANCE_ATTESTATION_ENABLED") == "1":
        gate = config[0]
        try:
            attestor = enrolled_attestor(env, instance=gate.instance, producer=gate.producer)
        except AttestationUnavailable:
            # Do not report a publishable success without the opted-in
            # attestation. No auto-generated or legacy signing fallback.
            return CryptoService(None)
    return CryptoService(config, attestor=attestor)


if __name__ == "crypto_service":
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    app = make_app(os.environ)
