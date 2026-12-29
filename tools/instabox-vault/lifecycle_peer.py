"""Challenge-only native Vault peer proof. Never a data or power API."""

import asyncio
import json
from http.client import HTTPConnection, HTTPException

HOST = "hive-vault-transport.hive-vault.internal"
PATH = "/admin/lifecycle/peer-proof"
LIMIT = 1024


class PeerProbeDenied(RuntimeError):
    pass


def _strict_json(raw):
    def pairs(values):
        result = {}
        for key, value in values:
            if key in result:
                raise ValueError("Duplicate field")
            result[key] = value
        return result
    value = json.loads(raw, object_pairs_hook=pairs)
    if type(value) is not dict:
        raise ValueError("Invalid response")
    return value


def native_peer_request(document, credential, *, connection=HTTPConnection):
    """Pinned private mesh only, no redirect, proxy, retry or provider/data path."""
    body = json.dumps(document, separators=(",", ":")).encode("ascii")
    conn = None
    try:
        conn = connection(HOST, 8000, timeout=3)
        conn.request("POST", PATH, body, {
            "Authorization": "Bearer " + credential,
            "Content-Type": "application/json", "Content-Length": str(len(body)),
        })
        response = conn.getresponse()
        lengths = response.headers.get_all("Content-Length", [])
        types = response.headers.get_all("Content-Type", [])
        if (response.status != 200 or types != ["application/json"]
                or len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal()
                or len(lengths[0]) > 4 or not 0 < int(lengths[0]) <= LIMIT
                or response.getheader("Location") or response.getheader("Transfer-Encoding")
                or response.getheader("Content-Encoding")):
            raise PeerProbeDenied("Peer unavailable")
        raw = response.read(int(lengths[0]))
        if len(raw) != int(lengths[0]):
            raise PeerProbeDenied("Incomplete peer proof")
        return _strict_json(raw)
    except (OSError, HTTPException, ValueError, UnicodeError, TypeError):
        raise PeerProbeDenied("Peer unavailable") from None
    finally:
        if conn is not None:
            conn.close()


async def peer_request(document, credential):
    # The mesh request is bounded; cancellation never reports a success or
    # authorizes another side effect. The peer operation itself is read-only.
    return await asyncio.to_thread(native_peer_request, document, credential)
