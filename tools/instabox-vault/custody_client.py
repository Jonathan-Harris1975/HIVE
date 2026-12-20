"""The cryptography service's client for the private ciphertext transport."""

import hashlib
import hmac
from http.client import HTTPConnection, HTTPException
import json
import re
import time

MAX_BYTES = 33 * 1024 * 1024
# Use the exact same-region Koyeb private DNS name shown by the service.
HOST = "hive-vault-transport.hive-vault.internal"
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


class Custody:
    """Construct once from supervisor-pinned environment, never request fields."""

    def __init__(self, host, bearer, *, connection=HTTPConnection):
        if host != HOST or not TOKEN.fullmatch(bearer):
            raise CustodyUnavailable("Unsafe transport configuration")
        self._host = host
        self._bearer = bearer
        self._connection = connection

    def put(self, receipt, ciphertext):
        obj, sha, size = fields(receipt)
        check_bytes(ciphertext, sha, size)
        answer = self._request(obj, sha, size, ciphertext)
        try:
            doc = json.loads(answer)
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
        # Never follow redirects, use a proxy, or use a caller-selected URL.
        # Koyeb encrypts the underlying private service mesh. Do not expose port
        # 8000 as a public route. Keep this token distinct from InstaBox's key.
        conn = self._connection(self._host, 8000, timeout=200)
        limit = size if payload is None else 1024
        headers = {"Authorization": f"Bearer {self._bearer}", "X-Vault-SHA256": sha,
                   "X-Vault-Size": str(size), "Content-Length": "0" if payload is None else str(size)}
        path = f"/v1/objects/{obj}"
        if payload is None:
            path += "/restore"
        else:
            headers["Content-Type"] = BINARY
        start = time.monotonic()
        try:
            conn.request("POST" if payload is None else "PUT", path, payload, headers)
            response = conn.getresponse()
            lengths = response.headers.get_all("Content-Length", [])
            types = response.headers.get_all("Content-Type", [])
            hashes = response.headers.get_all("X-Vault-SHA256", [])
            size_ok = (len(lengths) == 1 and lengths[0].isascii() and lengths[0].isdecimal()
                       and len(lengths[0]) <= 8 and 0 < int(lengths[0]) <= limit)
            if (response.status != 200 or not size_ok or response.getheader("Transfer-Encoding")
                    or response.getheader("Content-Encoding")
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
            conn.close()
