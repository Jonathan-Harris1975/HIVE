"""Actual private ASGI challenge/readback with synthetic identities only."""
import asyncio
import json
import unittest
from datetime import UTC, datetime
from http.client import HTTPMessage

from crypto_service import CryptoService
from lifecycle_guard import (
    CREDENTIAL,
    FLAG,
    PAIR,
    PEER,
    PEER_CREDENTIAL,
    ROOT,
    AdmissionFence,
)
from lifecycle_peer import HOST, PATH, PeerProbeDenied, native_peer_request
from owner_delivery import PrivateOwnerDelivery
from private_app import PrivateApp
from transport_service import Service

CRYPTO = "C" * 43
TRANSPORT = "T" * 43
PEER_TOKEN = "P" * 43
ATTEMPT = "a" * 32
WALL = 1800000000.0


async def route(app, path, method, bearer, body=None, *, extra=(), query=b"", raw=None):
    events, reads = [], []
    headers = [(b"authorization", ("Bearer " + bearer).encode("ascii")), *extra]
    if body is not None or raw is not None:
        data = raw if raw is not None else json.dumps(body).encode("ascii")
        headers += [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode())]
    else:
        data = b""

    async def receive():
        reads.append(True)
        return {"type": "http.request", "body": data}

    async def send(event):
        events.append(event)

    await app({"type": "http", "raw_path": path, "method": method, "headers": headers, "query_string": query}, receive, send)
    return events[0]["status"], json.loads(events[1]["body"]), reads


class PeerRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.wall = WALL
        self.mono = 1000.0
        self.transport = AdmissionFence("vault-transport", TRANSPORT, peer_credential=PEER_TOKEN,
                                        wall=lambda: self.wall, monotonic=lambda: self.mono)
        self.transport_app = Service(object(), fence=self.transport)
        self.calls = []

        async def mesh(challenge, token):
            self.calls.append(challenge)
            status, body, _ = await route(self.transport_app, PEER, "POST", token, challenge)
            if status != 200:
                raise PeerProbeDenied("fixture denied")
            return body

        self.crypto = AdmissionFence("vault-crypto", CRYPTO, peer_credential=PEER_TOKEN,
                                     peer_client=mesh, wall=lambda: self.wall, monotonic=lambda: self.mono)
        self.crypto_app = PrivateApp(CryptoService(object()), PrivateOwnerDelivery(object()), fence=self.crypto)
        self.request = {"requestId": ATTEMPT, "cryptoBootId": self.crypto.boot_id, "transportBootId": self.transport.boot_id}

    async def test_exact_crypto_transport_distinct_proof_and_independent_readback(self):
        status, crypto, _ = await route(self.crypto_app, PAIR, "POST", CRYPTO, self.request)
        self.assertEqual(status, 200)
        self.assertEqual(crypto["schema"], "vault-private-readiness/v1")
        self.assertTrue(crypto["authenticated"] and crypto["noData"])
        self.assertEqual({k: crypto[k] for k in self.request}, self.request)
        self.assertEqual(len(self.calls), 1)
        path = ROOT + b"/pair-proof/" + crypto["proofId"].encode("ascii")
        status, transport, _ = await route(self.transport_app, path, "GET", TRANSPORT)
        self.assertEqual(status, 200)
        self.assertEqual(transport, {**crypto, "schema": "vault-private-readiness-transport/v1"})
        self.assertFalse(self.crypto.snapshot(True)["provider_pause_safe"])
        self.assertFalse(self.transport.snapshot(True)["provider_pause_safe"])
        self.assertEqual(self.crypto.snapshot(True)["admission"], "closed")
        self.assertEqual(self.transport.snapshot(True)["admission"], "closed")

    async def test_scope_and_identity_denials_before_any_peer_request(self):
        for path, method, credential, body, expected in [
            (PAIR, "POST", PEER_TOKEN, self.request, 401),
            (PAIR, "POST", TRANSPORT, self.request, 401),
            (PAIR, "POST", CRYPTO, {**self.request, "cryptoBootId": "0" * 32}, 409),
            (PAIR, "POST", CRYPTO, {**self.request, "requestId": "bad"}, 400),
            (PAIR, "POST", CRYPTO, {**self.request, "extra": "0" * 32}, 400),
            (PEER, "POST", PEER_TOKEN, self.request, 404),
            (ROOT + b"/open", "POST", PEER_TOKEN, {"boot_id": self.crypto.boot_id, "intent_id": ATTEMPT}, 401),
        ]:
            self.assertEqual((await route(self.crypto_app, path, method, credential, body))[0], expected)
        self.assertEqual(self.calls, [])
        self.assertEqual((await route(self.transport_app, PAIR, "POST", TRANSPORT, self.request))[0], 404)
        self.assertEqual((await route(self.transport_app, PEER, "POST", TRANSPORT, self.request))[0], 401)
        self.assertEqual((await route(self.transport_app, ROOT + b"/drain", "POST", PEER_TOKEN,
                                      {"boot_id": self.transport.boot_id, "intent_id": ATTEMPT}))[0], 401)
        self.assertEqual((await route(self.crypto_app, PAIR, "POST", CRYPTO,
                                      {**self.request, "transportBootId": "0" * 32}))[0], 409)
        self.assertEqual((await route(self.crypto_app, PAIR, "POST", CRYPTO, self.request, query=b"other=1"))[0], 404)

    async def test_challenge_replay_conflict_expiry_drain_and_restart(self):
        status, proof, _ = await route(self.crypto_app, PAIR, "POST", CRYPTO, self.request)
        self.assertEqual(status, 200)
        challenge = self.calls[0]
        path = ROOT + b"/pair-proof/" + proof["proofId"].encode("ascii")
        same = (await route(self.transport_app, PEER, "POST", PEER_TOKEN, challenge))[1]
        self.assertEqual(same, {**proof, "schema": "vault-private-readiness-transport/v1"})
        self.assertEqual((await route(self.transport_app, PEER, "POST", PEER_TOKEN,
                                      {**challenge, "requestId": "b" * 32}))[0], 409)
        self.assertEqual((await route(self.transport_app, path, "GET", PEER_TOKEN))[0], 401)
        self.assertEqual((await route(self.transport_app, path, "GET", CRYPTO))[0], 401)
        self.mono += 61
        self.wall += 61
        self.assertEqual((await route(self.transport_app, path, "GET", TRANSPORT))[0], 409)
        self.assertEqual((await route(self.transport_app, PEER, "POST", PEER_TOKEN, challenge))[0], 409)
        # Even a fresh timestamp cannot reuse a retained expired proof ID.
        issued = datetime.fromtimestamp(self.wall, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        self.assertEqual((await route(self.transport_app, PEER, "POST", PEER_TOKEN,
                                      {**challenge, "issuedAt": issued}))[0], 409)
        self.assertEqual((await route(self.crypto_app, PAIR, "POST", CRYPTO, self.request))[0], 200)
        new = AdmissionFence("vault-transport", TRANSPORT, peer_credential=PEER_TOKEN)
        self.assertEqual((await route(Service(object(), fence=new), path, "GET", TRANSPORT))[0], 409)
        self.transport.transition("drain", self.transport.boot_id, "b" * 32, True)
        self.assertEqual((await route(self.crypto_app, PAIR, "POST", CRYPTO, self.request))[0], 409)

    async def test_unverified_peer_or_drain_during_request_never_reports_ready(self):
        async def fake_proof(challenge, _):
            return {"schema": "vault-private-readiness-transport/v1", **{k: challenge[k] for k in
                    ("requestId", "transportBootId", "cryptoBootId", "proofId")}, "checkedAt": "invalid",
                    "authenticated": True, "noData": True}
        self.crypto._peer_client = fake_proof
        self.assertEqual((await route(self.crypto_app, PAIR, "POST", CRYPTO, self.request))[0], 409)
        entered, proceed = asyncio.Event(), asyncio.Event()

        async def pending(challenge, token):
            entered.set()
            await proceed.wait()
            result = (await route(self.transport_app, PEER, "POST", token, challenge))[1]
            return result

        self.crypto._peer_client = pending
        task = asyncio.create_task(route(self.crypto_app, PAIR, "POST", CRYPTO, self.request))
        await entered.wait()
        self.crypto.transition("drain", self.crypto.boot_id, "b" * 32, True)
        proceed.set()
        self.assertEqual((await task)[0], 409)
        before = len(self.calls)
        self.assertEqual((await route(self.crypto_app, PAIR, "POST", CRYPTO, self.request))[0], 409)
        self.assertEqual(len(self.calls), before)

    async def test_cancelled_probe_has_no_response_and_default_off_shared_tokens_fail_closed(self):
        entered = asyncio.Event()

        async def pending(_challenge, _token):
            entered.set()
            await asyncio.Event().wait()

        self.crypto._peer_client = pending
        task = asyncio.create_task(route(self.crypto_app, PAIR, "POST", CRYPTO, self.request))
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.crypto.snapshot(True)["provider_pause_safe"])
        off = AdmissionFence.from_env({}, "vault-crypto")
        self.assertIsNone(off)
        shared = AdmissionFence.from_env({FLAG: "1", CREDENTIAL: CRYPTO, PEER_CREDENTIAL: CRYPTO}, "vault-crypto")
        self.assertIsNone(shared.credential)
        self.assertIsNone(shared.peer_credential)
        reused = AdmissionFence.from_env({FLAG: "1", CREDENTIAL: CRYPTO, PEER_CREDENTIAL: PEER_TOKEN,
                                          "HIVE_VAULT_CRYPTO_CALLER_TOKEN": PEER_TOKEN}, "vault-crypto")
        self.assertIsNone(reused.peer_credential)

    def test_native_peer_request_pins_only_transport_path_and_denies_redirect(self):
        document = {**self.request, "proofId": "b" * 32, "issuedAt": "2027-01-15T08:00:00.000Z"}
        raw = b'{"fixture":true}'
        traces = []

        class Response:
            status = 200
            headers = HTTPMessage()

            def getheader(self, name):
                return self.headers.get(name)

            def read(self, _):
                return raw

        Response.headers.add_header("Content-Length", str(len(raw)))
        Response.headers.add_header("Content-Type", "application/json")

        class Connection:
            def __init__(self, host, port, timeout):
                traces.append((host, port, timeout))

            def request(self, method, path, body, headers):
                traces.append((method, path, json.loads(body), headers["Authorization"]))

            def getresponse(self):
                return Response()

            def close(self):
                traces.append("closed")

        self.assertEqual(native_peer_request(document, PEER_TOKEN, connection=Connection), {"fixture": True})
        self.assertEqual(traces[0], (HOST, 8000, 3))
        self.assertEqual(traces[1], ("POST", PATH, document, "Bearer " + PEER_TOKEN))
        Response.status = 302
        with self.assertRaises(PeerProbeDenied):
            native_peer_request(document, PEER_TOKEN, connection=Connection)


if __name__ == "__main__":
    unittest.main(verbosity=2)
