"""Default-off, private process admission fence, not authority to pause Koyeb.

Only the independent lifecycle controller credential can observe or change
process admission. A boot-local receipt explicitly cannot authorize a power
mutation; MAST must separately prove exact deployment, transport and durable
custody state. No data-plane credentials or provider calls are used here.
"""

import asyncio
import hmac
import json
import re
import threading
import time
import uuid
from datetime import UTC, datetime

from lifecycle_peer import PeerProbeDenied, peer_request
from work_custody import ENABLE as WORK_FLAG, OWNER_FLAG, CustodyDenied, ROLES, Work, WorkCustody

FLAG = "HIVE_VAULT_LIFECYCLE_ENABLED"
CREDENTIAL = "HIVE_VAULT_LIFECYCLE_TOKEN"
PEER_CREDENTIAL = "HIVE_VAULT_PEER_PROBE_TOKEN"
IDENTITY = re.compile(r"[0-9a-f]{32}\Z")
TOKEN = re.compile(r"[A-Za-z0-9_-]{43,86}\Z")
ROOT = b"/admin/lifecycle"
LANES = {"seal", "owner-inbound", "owner-outbound", "transport"}
PAIR = ROOT + b"/pair-readiness"
PEER = ROOT + b"/peer-proof"
PROOF = re.compile(ROOT + rb"/pair-proof/([0-9a-f]{32})\Z")
BOOT_PROOF = re.compile(ROOT + rb"/boot-custody-proof/([0-9a-f]{32})\Z")
PROOF_FIELDS = {"requestId", "transportBootId", "cryptoBootId", "proofId"}
REQUEST_FIELDS = PROOF_FIELDS - {"proofId"}
PEER_FIELDS = PROOF_FIELDS | {"issuedAt"}
ISO_UTC = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z")
PROOF_TTL = 60
PROOF_RETENTION = 600
PROOF_LIMIT = 128


class AdmissionFence:
    """Atomic gate shared between async HTTP requests and the relay thread."""

    def __init__(self, service, credential, *, peer_credential=None, peer_client=peer_request, wall=time.time, monotonic=time.monotonic,
                 work_custody=None, durable_required=False, owner_receipts=False):
        if service not in {"vault-crypto", "vault-transport"}:
            raise ValueError("Invalid service")
        self.service = service
        self.credential = credential
        self.peer_credential = peer_credential if peer_credential != credential else None
        self._peer_client = peer_client
        self._wall = wall
        self._monotonic = monotonic
        self._proofs = {}
        self.boot_id = uuid.uuid4().hex
        self._lock = threading.Lock()
        self._open = False
        self._phase = "boot_closed"
        self._intent = None
        self._active = {lane: 0 for lane in LANES}
        self._work_custody = work_custody
        self._durable_required = durable_required or work_custody is not None
        self._admitted = {}
        self.owner_receipts = owner_receipts

    @classmethod
    def from_env(cls, env, service):
        value = env.get(FLAG, "0")
        selected = env.get(WORK_FLAG, "0")
        owner = env.get(OWNER_FLAG, "0")
        if value == "0" and selected == "0" and owner == "0":
            return None
        credential = env.get(CREDENTIAL, "")
        # Malformed selection or shared/missing credential leaves admission
        # closed; never silently revert to an unguarded service.
        if value != "1" or not isinstance(credential, str) or not TOKEN.fullmatch(credential) or any(
                key != CREDENTIAL and key.endswith(("_TOKEN", "_HMAC", "_SECRET", "_API_KEY"))
                and other == credential for key, other in env.items()):
            credential = None
        peer = env.get(PEER_CREDENTIAL, "")
        if (not credential or not isinstance(peer, str) or not TOKEN.fullmatch(peer) or any(
                key != PEER_CREDENTIAL and key.endswith(("_TOKEN", "_HMAC", "_SECRET", "_API_KEY"))
                and other == peer for key, other in env.items())):
            peer = None
        work_custody = None
        if selected != "0":
            try:
                work_custody = WorkCustody.from_env(env, service)
            except CustodyDenied:
                pass  # opted-in malformed configuration stays closed
        if owner != "0" and (owner != "1" or selected != "1" or service != "vault-crypto"):
            credential = None
            work_custody = None
        return cls(service, credential, peer_credential=peer, work_custody=work_custody,
                   durable_required=selected != "0" or owner != "0", owner_receipts=owner != "0")

    def enter(self, lane):
        with self._lock:
            # Legacy local API cannot bypass a selected durable authority.
            if self._durable_required or lane not in self._active or not self._open:
                return False
            self._active[lane] += 1
            return True

    def leave(self, lane):
        with self._lock:
            if self._active.get(lane, 0) < 1:
                raise RuntimeError("Admission accounting mismatch")
            self._active[lane] -= 1

    def owner_ready(self):
        with self._lock:
            return self.owner_receipts and self._open and self._work_custody is not None

    def admit(self, lane, delivery=None):
        """Reserve locally before durable admission; an ambiguous begin never runs data work."""
        with self._lock:
            if (lane not in ROLES[self.service] or not self._open
                    or (self._durable_required and self._work_custody is None)):
                return None
            if lane in {"owner-inbound", "owner-outbound"}:
                if self.owner_receipts != (delivery is not None) or (delivery is not None and
                        (type(delivery) is not str or not IDENTITY.fullmatch(delivery))):
                    return None
            elif delivery is not None:
                return None
            work = Work(self.service, lane, self.boot_id, self._intent, uuid.uuid4().hex, delivery)
            self._active[lane] += 1
            self._admitted[work.work] = work
        try:
            if self._work_custody is not None and self._work_custody.begin(work) is not True:
                raise CustodyDenied("Unconfirmed durable admission")
            return work
        except CustodyDenied:
            # The authority might have committed. Never send a terminal or run
            # data work without exact admission; a committed row remains held.
            self.settle(work)
            return None

    def settle(self, work, terminal=None):
        """Release local accounting; only a proven terminal may finish durable custody."""
        with self._lock:
            if self._admitted.get(work.work) is not work:
                raise RuntimeError("Admission identity mismatch")
            del self._admitted[work.work]
        try:
            if self._work_custody is not None and terminal is not None:
                try:
                    self._work_custody.finish(work, terminal)
                except CustodyDenied:
                    pass  # unknown finish is never retried
        finally:
            self.leave(work.lane)

    async def admit_async(self, lane, delivery=None):
        # Hold local reservation through the worker even if the caller cancels.
        task = asyncio.create_task(asyncio.to_thread(self.admit, lane, delivery))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            def abandoned(done):
                if not done.cancelled() and done.exception() is None and done.result() is not None:
                    self.settle(done.result())
            task.add_done_callback(abandoned)
            raise

    async def settle_async(self, work, terminal=None):
        task = asyncio.create_task(asyncio.to_thread(self.settle, work, terminal))
        await asyncio.shield(task)

    def snapshot(self, configured):
        with self._lock:
            active = sum(self._active.values())
            return {"schema": "vault-lifecycle/v1", "service": self.service,
                    "boot_id": self.boot_id, "intent_id": self._intent,
                    "configured": configured is True, "admission": "open" if self._open else "closed",
                    "active": active, "phase": self._phase, "locally_drained": self._phase == "drain" and active == 0,
                    "provider_pause_safe": False, "cross_service_ready": False}

    def transition(self, action, boot_id, intent_id, configured):
        if not self.credential or not IDENTITY.fullmatch(boot_id) or not IDENTITY.fullmatch(intent_id):
            return False
        with self._lock:
            if boot_id != self.boot_id:
                return False
            # A drain closes admission before reporting active work. Only the
            # exact same intent can reopen this boot, after work has settled.
            if action == "drain":
                if not self._open and self._intent not in (None, intent_id):
                    return False
                self._open = False
                self._phase = "drain"
                self._intent = intent_id
                return True
            if action == "open" and self._open and self._intent == intent_id and configured is True:
                return True
            if (action != "open" or configured is not True or sum(self._active.values()) != 0
                    or self._durable_required and self._work_custody is None
                    or self._intent not in (None, intent_id)):
                return False
            self._open = True
            self._phase = "open"
            self._intent = intent_id
            return True

    def _proof_allowed(self, boot_id, configured):
        # Open warm boots may prove a fresh owner attempt without altering a
        # previous lifecycle admission. A drained boot is never reopened here.
        return configured is True and boot_id == self.boot_id and self._phase in {"boot_closed", "open"}

    def issue_peer_proof(self, challenge, configured):
        with self._lock:
            if not self._proof_allowed(challenge["transportBootId"], configured):
                return None
            try:
                issued = datetime.fromisoformat(challenge["issuedAt"]).timestamp()
            except (ValueError, TypeError):
                return None
            if not self._wall() - 10 <= issued <= self._wall() + 5:
                return None
            now = self._monotonic()
            expired = [key for key, (seen, _) in self._proofs.items() if now - seen >= PROOF_RETENTION]
            for key in expired:
                del self._proofs[key]
            known = self._proofs.get(challenge["proofId"])
            if known:
                seen, evidence = known
                if now - seen >= PROOF_TTL or any(evidence[k] != challenge[k] for k in PROOF_FIELDS):
                    return None
                return evidence.copy()
            if len(self._proofs) >= PROOF_LIMIT:
                return None
            checked = datetime.fromtimestamp(self._wall(), UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            evidence = {"schema": "vault-private-readiness-transport/v1",
                        **{k: challenge[k] for k in ("requestId", "transportBootId", "cryptoBootId", "proofId")},
                        "checkedAt": checked, "authenticated": True, "noData": True}
            self._proofs[challenge["proofId"]] = (now, evidence)
            return evidence.copy()

    def read_peer_proof(self, proof_id, configured):
        with self._lock:
            known = self._proofs.get(proof_id)
            if not known:
                return None
            seen, evidence = known
            if (self._monotonic() - seen >= PROOF_TTL
                    or not self._proof_allowed(evidence["transportBootId"], configured)):
                return None
            return evidence.copy()

    async def prove_pair(self, document, configured):
        with self._lock:
            if not self._proof_allowed(document["cryptoBootId"], configured):
                return None
        issued = datetime.fromtimestamp(self._wall(), UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        challenge = {**document, "proofId": uuid.uuid4().hex, "issuedAt": issued}
        try:
            async with asyncio.timeout(4):
                proof = await self._peer_client(challenge, self.peer_credential)
            if (type(proof) is not dict or set(proof) != PROOF_FIELDS | {"schema", "checkedAt", "authenticated", "noData"}
                    or proof["schema"] != "vault-private-readiness-transport/v1"
                    or proof["authenticated"] is not True or proof["noData"] is not True
                    or any(proof[k] != challenge[k] for k in PROOF_FIELDS)
                    or not isinstance(proof["checkedAt"], str)
                    or not ISO_UTC.fullmatch(proof["checkedAt"])):
                return None
            checked = datetime.fromisoformat(proof["checkedAt"]).timestamp()
            if not self._wall() - PROOF_TTL <= checked <= self._wall() + 5:
                return None
        except (PeerProbeDenied, TimeoutError, OSError, ValueError, TypeError):
            return None
        with self._lock:
            if not self._proof_allowed(document["cryptoBootId"], configured):
                return None
        # The controller independently reads precisely this transport receipt.
        return {**proof, "schema": "vault-private-readiness/v1"}

    def boot_custody_proof(self, request_id, configured):
        # Read-only snapshot, signed by this role's work authority key, not
        # the requesting lifecycle control key. SAGE owns the one-use nonce.
        with self._lock:
            if (not self.credential or self._work_custody is None or configured is not True
                    or self._open or sum(self._active.values()) != 0
                    or not IDENTITY.fullmatch(request_id)
                    or self._phase not in {"boot_closed", "drain"}
                    or (self._phase == "boot_closed" and self._intent is not None)
                    or (self._phase == "drain" and (not self._intent or not IDENTITY.fullmatch(self._intent)))):
                return None
            document = {"version": 1, "role": self.service, "requestId": request_id,
                        "bootId": self.boot_id, "localIntentId": self._intent, "phase": self._phase,
                        "admission": "closed", "configured": True, "active": 0,
                        "observedAt": datetime.fromtimestamp(self._wall(), UTC).isoformat(
                            timespec="milliseconds").replace("+00:00", "Z")}
            return {**document, "proof": self._work_custody.sign_boot_proof(document)}

    async def handle(self, scope, receive, send, configured):
        """Exact private route; separate peer scope, no file/provider operations."""
        path, method = scope.get("raw_path"), scope.get("method")
        proof_match = PROOF.fullmatch(path or b"") if self.service == "vault-transport" and method == "GET" else None
        peer_route = self.service == "vault-transport" and path == PEER and method == "POST"
        pair_route = self.service == "vault-crypto" and path == PAIR and method == "POST"
        boot_match = BOOT_PROOF.fullmatch(path or b"") if method == "GET" else None
        normal = (path, method) in {(ROOT, "GET"), (ROOT + b"/open", "POST"), (ROOT + b"/drain", "POST")}
        if scope.get("root_path") or scope.get("query_string") or not (normal or peer_route or pair_route or proof_match or boot_match):
            return await respond(send, 404, {"status": "not_found"})
        credential = self.peer_credential if peer_route else self.credential
        if not credential or not self.credential or ((pair_route or proof_match) and not self.peer_credential):
            return await respond(send, 503, {"status": "unavailable"})
        headers = scope.get("headers", ())
        auth = [v for k, v in headers if k == b"authorization"]
        if len(auth) != 1 or not hmac.compare_digest(auth[0], ("Bearer " + credential).encode("ascii")):
            return await respond(send, 401, {"status": "denied"})
        if method == "GET" and any(
                k in {b"transfer-encoding", b"content-encoding"} or k == b"content-length" and v != b"0"
                for k, v in headers):
            return await respond(send, 400, {"status": "invalid_request"})
        if boot_match:
            proof = self.boot_custody_proof(boot_match[1].decode("ascii"), configured)
            return await respond(send, 200 if proof else 409, proof or {"status": "proof_unavailable"})
        if proof_match:
            proof = self.read_peer_proof(proof_match[1].decode("ascii"), configured)
            return await respond(send, 200 if proof else 409, proof or {"status": "proof_unavailable"})
        if method == "POST":
            expected = PEER_FIELDS if peer_route else REQUEST_FIELDS if pair_route else {"boot_id", "intent_id"}
            try:
                document = await exact_body(receive, headers, expected)
            except (TimeoutError, TypeError, ValueError, UnicodeError):
                return await respond(send, 400, {"status": "invalid_request"})
            if peer_route:
                proof = self.issue_peer_proof(document, configured)
                return await respond(send, 200 if proof else 409, proof or {"status": "proof_unavailable"})
            if pair_route:
                proof = await self.prove_pair(document, configured)
                return await respond(send, 200 if proof else 409, proof or {"status": "proof_unavailable"})
            action = "open" if path == ROOT + b"/open" else "drain"
            if not self.transition(action, document["boot_id"], document["intent_id"], configured):
                return await respond(send, 409, {"status": "intent_conflict"})
        return await respond(send, 200, self.snapshot(configured))


async def exact_body(receive, headers, expected):
    lengths = [v for k, v in headers if k == b"content-length"]
    types = [v for k, v in headers if k == b"content-type"]
    if (len(lengths) != 1 or not re.fullmatch(rb"[1-9][0-9]{0,2}", lengths[0])
            or int(lengths[0]) > 300 or types != [b"application/json"]
            or any(k in {b"transfer-encoding", b"content-encoding"} for k, _ in headers)):
        raise ValueError("Invalid framing")
    raw = bytearray()
    async with asyncio.timeout(2):
        while True:
            event = await receive()
            if event.get("type") != "http.request":
                raise ValueError("Invalid message")
            raw.extend(event.get("body", b""))
            if len(raw) > int(lengths[0]):
                raise ValueError("Invalid length")
            if not event.get("more_body"):
                break
    if len(raw) != int(lengths[0]):
        raise ValueError("Incomplete message")
    document = strict_json(raw)
    if set(document) != expected or any(
            type(document[k]) is not str or not (ISO_UTC if k == "issuedAt" else IDENTITY).fullmatch(document[k])
            for k in document):
        raise ValueError("Invalid identity")
    return document


def strict_json(raw):
    def pairs(values):
        result = {}
        for key, value in values:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = value
        return result
    value = json.loads(raw, object_pairs_hook=pairs)
    if type(value) is not dict:
        raise ValueError("Invalid JSON")
    return value


def lifecycle_path(scope):
    return scope.get("type") == "http" and (
        scope.get("raw_path") == ROOT or (scope.get("raw_path") or b"").startswith(ROOT + b"/"))


async def respond(send, status, body):
    raw = json.dumps(body, separators=(",", ":")).encode("ascii")
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"cache-control", b"no-store"),
                            (b"content-length", str(len(raw)).encode("ascii"))]})
    await send({"type": "http.response.body", "body": raw})
