"""Staged role-scoped durable work custody; no power mutation authority."""
from dataclasses import dataclass
import http.client
import hmac
import json
import re
import ssl
import time

HOST = "sage.jonathan-harris.online"
PREFIX = "/v1/egress/hive-vault/work-custody"
ENABLE = "HIVE_VAULT_WORK_CUSTODY_ENABLED"
OWNER_FLAG = "HIVE_VAULT_OWNER_RECEIPTS_ENABLED"
CREDENTIAL = "HIVE_VAULT_WORK_CUSTODY_TOKEN"
ROLES = {"vault-crypto": {"seal", "owner-inbound", "owner-outbound"},
         "vault-transport": {"transport"}}
ID = re.compile(r"[a-f0-9]{32}\Z")
TOKEN = re.compile(r"[A-Za-z0-9_-]{43,86}\Z")
TERMINALS = {"no_effect", "confirmed"}
TIMEOUT = 4
MAX = 1024


class CustodyDenied(Exception):
    """Unconfirmed durable mutation; do not retry or assume it was unsent."""


@dataclass(frozen=True, repr=False)
class Work:
    service: str
    lane: str
    boot: str
    epoch: str
    work: str
    delivery: str | None = None

    def document(self):
        if (self.service not in ROLES or self.lane not in ROLES[self.service]
                or not all(type(x) is str and ID.fullmatch(x) for x in (self.boot, self.epoch, self.work))):
            raise CustodyDenied("Invalid durable work identity")
        doc = {"version": 1, "service": self.service, "lane": self.lane,
               "bootId": self.boot, "epochId": self.epoch, "workId": self.work}
        if self.delivery is not None:
            if self.service != "vault-crypto" or self.lane not in {"owner-inbound", "owner-outbound"} or not ID.fullmatch(self.delivery):
                raise CustodyDenied("Invalid owner delivery identity")
            doc["deliveryId"] = self.delivery
        return doc


def strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate response field")
        result[key] = value
    return result


def encode(document):
    return json.dumps(document, separators=(",", ":"), sort_keys=True, allow_nan=False).encode("ascii")


def exchange(path, token, body):
    # Fixed, TLS-verified host; no proxy, redirects, retries, or body logging.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    deadline = time.monotonic() + TIMEOUT
    conn = http.client.HTTPSConnection(HOST, 443, timeout=TIMEOUT, context=context)
    try:
        conn.connect()
        stream = conn.sock
        def bound():
            remaining = deadline-time.monotonic()
            if remaining <= 0 or stream is None:
                raise CustodyDenied("Unconfirmed durable response")
            stream.settimeout(remaining)
        bound()
        conn.request("POST", path, body=body, headers={
            "Authorization": "Bearer " + token, "Content-Type": "application/json",
            "Accept": "application/json", "Accept-Encoding": "identity",
            "Content-Length": str(len(body)),
        })
        bound()
        remote = conn.getresponse()
        with remote:
            headers = remote.headers
            sizes = headers.get_all("Content-Length", [])
            if (remote.status != 200 or headers.get_all("Content-Type", []) != ["application/json"]
                    or headers.get_all("Cache-Control", []) != ["no-store"]
                    or any(headers.get_all(x, []) for x in ("Content-Encoding", "Transfer-Encoding", "Location"))
                    or len(sizes) != 1 or not re.fullmatch(r"[1-9][0-9]{0,3}", sizes[0])
                    or int(sizes[0]) > MAX):
                raise CustodyDenied("Unconfirmed durable response")
            raw = bytearray()
            while len(raw) < int(sizes[0]):
                bound()
                part = remote.read1(int(sizes[0])-len(raw))
                if not part:
                    raise CustodyDenied("Unconfirmed durable response")
                raw.extend(part)
            if time.monotonic() >= deadline:
                raise CustodyDenied("Unconfirmed durable response")
            return bytes(raw)
    finally:
        conn.close()


class WorkCustody:
    def __init__(self, service, token, *, request=exchange):
        if service not in ROLES or not isinstance(token, str) or not TOKEN.fullmatch(token):
            raise CustodyDenied("Invalid durable role configuration")
        self.service = service
        self._token = token
        self._request = request

    @classmethod
    def from_env(cls, env, service):
        token = env.get(CREDENTIAL, "")
        if (env.get(ENABLE) != "1" or not isinstance(token, str) or not TOKEN.fullmatch(token)
                or any(key != CREDENTIAL and key.endswith(("_TOKEN", "_HMAC", "_SECRET", "_API_KEY"))
                       and value == token for key, value in env.items())):
            raise CustodyDenied("Independent durable identity required")
        return cls(service, token)

    def _action(self, work, action, terminal=None):
        try:
            doc = work.document()
            if work.service != self.service or action not in {"begin", "finish"}:
                raise CustodyDenied("Invalid durable scope")
            if action == "finish":
                if terminal not in TERMINALS or work.delivery is not None:
                    raise CustodyDenied("Invalid durable terminal")
                proposal = {**doc, "terminal": terminal}
            else:
                proposal = doc
            raw = self._request(f"{PREFIX}/{self.service}/{action}", self._token, encode(proposal))
            if type(raw) is not bytes or not 0 < len(raw) <= MAX:
                raise CustodyDenied("Invalid durable receipt")
            receipt = json.loads(raw, object_pairs_hook=strict_object)
            expected = {**doc, "ok": True, "state": "admitted" if action == "begin" else "finished"}
            if action == "finish":
                expected["terminal"] = terminal
            if type(receipt) is not dict or receipt != expected or type(receipt.get("version")) is not int or receipt.get("ok") is not True:
                raise CustodyDenied("Unconfirmed durable receipt")
            return True
        except (CustodyDenied, OSError, http.client.HTTPException, TypeError, ValueError, RecursionError):
            raise CustodyDenied("Unconfirmed durable mutation") from None

    def sign_boot_proof(self, document):
        # The role's existing segregated durable-work credential never leaves
        # this runtime. Domain separation prevents other protocol receipt use.
        if document.get("role") != self.service:
            raise CustodyDenied("Invalid boot proof scope")
        return hmac.digest(self._token.encode("ascii"),
                           b"vault-boot-custody-proof/v1\n" + encode(document), "sha256").hex()

    def begin(self, work):
        return self._action(work, "begin")

    def finish(self, work, terminal):
        return self._action(work, "finish", terminal)
