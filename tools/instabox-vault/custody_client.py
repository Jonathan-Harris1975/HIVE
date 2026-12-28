"""The cryptography service's client for the private ciphertext transport."""

import hashlib
import hmac
from http.client import HTTPConnection, HTTPSConnection, HTTPException
import json
import re
import time

MAX_BYTES = 33 * 1024 * 1024
# Use the exact same-region Koyeb private DNS name shown by the service.
HOST = "hive-vault-transport.hive-vault.internal"
# This alternative transmits ciphertext only, through a fixed HTTPS SAGE
# route. Never derive a host, port or prefix from deployment/user input.
SAGE_HOST = "sage.jonathan-harris.online"
SAGE_PREFIX = "/v1/egress/hive-vault/custody"
SAGE_ENABLE = "HIVE_VAULT_CUSTODY_SAGE_ENABLED"
SAGE_TOKEN = "HIVE_VAULT_SAGE_CUSTODY_TOKEN"

HEX = re.compile(r"[0-9a-f]{64}\Z")
ID = re.compile(r"[0-9a-f]{32}\Z")
TOKEN = re.compile(r"[A-Za-z0-9_-]{43,86}\Z")
BINARY = "application/octet-stream"


class CustodyUnavailable(RuntimeError):
    pass


def fields(receipt):
    if type(receipt) is not dict or set(receipt) != {"object_id", "sha256", "size_bytes"}:
        raise CustodyUnavailable("Invalid receipt")
    obj = receipt["object_id"]
    sha = receipt["sha256"]
    size = receipt["size_bytes"]
    if (type(obj) is not str or not ID.fullmatch(obj) or type(sha) is not str
            or not HEX.fullmatch(sha) or type(size) is not int or not 0 < size <= MAX_BYTES):
        raise CustodyUnavailable("Invalid receipt")
    return obj, sha, size


def check_bytes(data, sha, size):
    if (type(data) is not bytes or len(data) != size or data[0] not in (0x84, 0x85, 0x86, 0xC1)
            or not hmac.compare_digest(hashlib.sha256(data).hexdigest(), sha)):
        raise CustodyUnavailable("Ciphertext does not match receipt")


def strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate custody response field")
        result[key] = value
    return result


class Custody:
    """Construct once from supervisor-pinned environment, never request fields."""

    def __init__(self, host, bearer, *, connection=None, sage_token=None):
        if (host not in (HOST, SAGE_HOST) or type(bearer) is not str
                or not TOKEN.fullmatch(bearer)):
            raise CustodyUnavailable("Unsafe transport configuration")
        if host == SAGE_HOST:
            if (type(sage_token) is not str or not TOKEN.fullmatch(sage_token)
                    or hmac.compare_digest(sage_token, bearer)):
                raise CustodyUnavailable("Unsafe SAGE custody identity")
        elif sage_token is not None:
            raise CustodyUnavailable("Unexpected SAGE custody identity")
        self._host = host
        self._bearer = bearer
        self._sage_token = sage_token
        self._connection = connection or (HTTPSConnection if host == SAGE_HOST else HTTPConnection)
        self._port = 443 if host == SAGE_HOST else 8000

    @classmethod
    def from_env(cls, env, bearer, *, distinct=()):
        """Fail closed on malformed selection; never fall back after SAGE selection."""
        selected = env.get(SAGE_ENABLE, "0")
        if selected == "0":
            return cls(HOST, bearer)
        if selected != "1":
            raise CustodyUnavailable("Invalid SAGE custody selection")
        token = env.get(SAGE_TOKEN)
        if (type(token) is not str or token in distinct or any(
                key != SAGE_TOKEN and key.startswith("HIVE_VAULT_")
                and key.endswith(("_TOKEN", "_HMAC", "_SECRET")) and value == token
                for key, value in env.items())):
            raise CustodyUnavailable("Independent SAGE custody identity required")
        return cls(SAGE_HOST, bearer, sage_token=token)

    def put(self, receipt, ciphertext):
        obj, sha, size = fields(receipt)
        check_bytes(ciphertext, sha, size)
        answer = self._request(obj, sha, size, ciphertext)
        try:
            doc = json.loads(answer, object_pairs_hook=strict_object)
        except (ValueError, UnicodeError, RecursionError):
            raise CustodyUnavailable("Invalid storage receipt") from None
        if (type(doc) is not dict or type(doc.get("size_bytes")) is not int
                or doc != {**receipt, "status": "stored"}):
            raise CustodyUnavailable("Invalid storage receipt")
        return doc

    def restore(self, receipt):
        obj, sha, size = fields(receipt)
        data = self._request(obj, sha, size, None)
        check_bytes(data, sha, size)
        return data

    def _request(self, obj, sha, size, payload):
        # Never follow redirects, use proxy environment variables, or accept
        # a caller-selected URL. The legacy private Koyeb route is encrypted
        # by its mesh. HTTPSConnection validates SAGE's certificate and name;
        # neither host may serve as an automatic fallback for the other.
        conn = None
        limit = size if payload is None else 1024
        headers = {"Authorization": f"Bearer {self._bearer}", "X-Vault-SHA256": sha,
                   "X-Vault-Size": str(size), "Content-Length": "0" if payload is None else str(size)}
        path = f"/v1/objects/{obj}"
        if self._sage_token is not None:
            # The edge authorizes this custody-only operation. Its restricted
            # binding/relay must translate the upstream bearer for transport;
            # no token, plaintext, recipient, model or browser identity here.
            headers["X-Sage-Upstream-Authorization"] = headers["Authorization"]
            headers["Authorization"] = f"Bearer {self._sage_token}"
            path = f"{SAGE_PREFIX}/objects/{obj}"
        if payload is None:
            path += "/restore"
        else:
            headers["Content-Type"] = BINARY
        start = time.monotonic()
        try:
            conn = self._connection(self._host, self._port, timeout=200)
            conn.request("POST" if payload is None else "PUT", path, payload, headers)
            response = conn.getresponse()
            lengths = response.headers.get_all("Content-Length", [])
            types = response.headers.get_all("Content-Type", [])
            hashes = response.headers.get_all("X-Vault-SHA256", [])
            size_ok = (len(lengths) == 1 and lengths[0].isascii() and lengths[0].isdecimal()
                       and len(lengths[0]) <= 8 and 0 < int(lengths[0]) <= limit)
            if (response.status != 200 or not size_ok or response.getheader("Transfer-Encoding")
                    or response.getheader("Content-Encoding")
                    or response.getheader("Location") or response.getheader("Content-Disposition")
                    or (payload is None and (types != [BINARY] or hashes != [sha] or int(lengths[0]) != size))
                    or (payload is not None and types != ["application/json"])):
                raise CustodyUnavailable("Transport did not confirm operation")
            data = bytearray()
            while len(data) < int(lengths[0]):
                if time.monotonic() - start > 205:
                    raise CustodyUnavailable("Transport timed out")
                part = response.read1(min(65536, int(lengths[0]) - len(data)))
                if not part:
                    raise CustodyUnavailable("Incomplete transport response")
                data.extend(part)
            return bytes(data)
        except (OSError, HTTPException):
            raise CustodyUnavailable("Transport unavailable") from None
        finally:
            if conn is not None:
                conn.close()
