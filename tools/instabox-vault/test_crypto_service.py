"""No provider network, no real keys, no real file contents."""

import asyncio
from threading import Event
import hashlib
import unittest

from crypto_service import BINARY, ROUTE, CryptoService, Gate
from ingestion_claims import ClaimUnavailable

NOW = 2000000
JOB = "c" * 32
INSTANCE = "d" * 32
FIXTURE = b"synthetic crypto test bytes"
SEALED = b"\x85synthetic ciphertext bytes"
GATE = Gate(INSTANCE, "approved-operator", "X" * 43, b"a" * 32, b"b" * 32)


def headers(payload=FIXTURE, *, time=NOW, proof=None, token=GATE.bearer, job=JOB):
    return [
        (b"authorization", ("Bearer " + token).encode()),
        (b"content-type", BINARY),
        (b"content-length", str(len(payload)).encode()),
        (b"x-vault-producer", GATE.producer.encode()),
        (b"x-vault-job-id", job.encode()),
        (b"x-vault-issued-at", str(time).encode()),
        (b"x-vault-proof", (proof or GATE.request_proof(job, time, payload)).encode()),
    ]


async def request(app, *, path=ROUTE, payload=FIXTURE, custom=None, called=None):
    sent = []
    parts = [payload[:1], payload[1:]]

    async def receive():
        if called is not None:
            called.append(True)
        return {"type": "http.request", "body": parts.pop(0), "more_body": bool(parts)}

    async def send(event):
        sent.append(event)

    await app({"type": "http", "method": "POST", "raw_path": path, "query_string": b"",
               "headers": custom if custom is not None else headers(payload)}, receive, send)
    return sent[0]["status"], dict(sent[0]["headers"]), sent[1]["body"]


class Engine:
    def __init__(self, trace, verified=True):
        self.trace = trace
        self.verified = verified

    def seal(self, payload):
        assert payload == FIXTURE
        self.trace.append("seal")
        return SEALED

    def verify(self, ciphertext):
        assert ciphertext == SEALED
        self.trace.append("verify")
        if not self.verified:
            raise ValueError("synthetic decryption failure")


class Transport:
    def __init__(self, trace, restored=SEALED):
        self.trace = trace
        self.restored = restored

    def put(self, receipt, ciphertext):
        assert ciphertext == SEALED and receipt["object_id"] == JOB
        self.trace.append("put")
        return {**receipt, "status": "stored"}

    def restore(self, receipt):
        assert receipt["object_id"] == JOB
        self.trace.append("restore")
        return self.restored


class Claims:
    def __init__(self, trace, available=True):
        self.trace = trace
        self.claims = set()
        self.available = available

    def claim(self, instance, job, time, digest, size):
        assert time == NOW and instance == INSTANCE
        assert digest == hashlib.sha256(SEALED).hexdigest() and size == len(SEALED)
        self.trace.append("claim")
        if not self.available or job in self.claims:
            raise ClaimUnavailable("synthetic claim denied")
        self.claims.add(job)
        return True


class CryptoGateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.trace = []
        self.engine = Engine(self.trace)
        self.transport = Transport(self.trace)
        self.claims = Claims(self.trace)

    def service(self):
        return CryptoService((GATE, self.engine, self.transport, self.claims), lambda: NOW)

    async def test_verified_round_trip_returns_only_authenticated_ciphertext_receipt(self):
        status, response, raw = await request(self.service())
        self.assertEqual(status, 201)
        self.assertEqual(self.trace, ["seal", "claim", "put", "restore", "verify"])
        self.assertIn(b"sealed_stored_restored", raw)
        self.assertNotIn(FIXTURE, raw)
        self.assertNotIn(SEALED, raw)
        self.assertEqual(response[b"x-vault-receipt-proof"].decode(),
                         GATE.response_proof(JOB, GATE.request_proof(JOB, NOW, FIXTURE), raw))

    async def test_gate_denies_missing_config_wrong_bearer_and_wrong_path_before_input(self):
        read = []
        self.assertEqual((await request(CryptoService(None), called=read))[0], 503)
        self.assertEqual((await request(self.service(), path=b"/v1/export", called=read))[0], 404)
        self.assertEqual((await request(self.service(), custom=headers(token="Q" * 43), called=read))[0], 401)
        self.assertEqual(read, [])
        self.assertEqual(self.trace, [])

    async def test_malformed_framing_and_claim_expiry_denied_before_provider(self):
        self.assertEqual((await request(self.service(), custom=headers() + [(b"content-length", b"9")]))[0], 400)
        self.assertEqual((await request(self.service(), custom=headers() + [(b"transfer-encoding", b"chunked")]))[0], 400)
        self.assertEqual((await request(self.service(), custom=headers(time=NOW - 90)))[0], 401)
        self.assertEqual((await request(self.service(), custom=headers(time=NOW + 1)))[0], 401)
        self.assertEqual(self.trace, [])

    async def test_reject_tampered_payload_and_truncated_body_before_claim(self):
        tampered = b"!" + FIXTURE[1:]
        self.assertEqual((await request(self.service(), payload=tampered, custom=headers()))[0], 401)
        self.assertEqual((await request(self.service(), payload=FIXTURE[:-1], custom=headers()))[0], 400)
        self.assertEqual(self.trace, [])

    async def test_durable_duplicate_stops_new_process_before_storage(self):
        self.assertEqual((await request(self.service()))[0], 201)
        self.trace.clear()
        self.assertEqual((await request(self.service()))[0], 503)
        self.assertEqual(self.trace, ["seal", "claim"])

    async def test_no_ledger_no_provider_call(self):
        self.claims.available = False
        self.assertEqual((await request(self.service()))[0], 503)
        self.assertEqual(self.trace, ["seal", "claim"])

    async def test_corrupted_restore_never_becomes_success_or_retries(self):
        self.transport.restored = SEALED[:-1] + b"X"
        status, response, raw = await request(self.service())
        self.assertEqual(status, 503)
        self.assertNotIn(b"x-vault-receipt-proof", response)
        self.assertNotIn(SEALED, raw)
        self.assertEqual(self.trace, ["seal", "claim", "put", "restore"])

    async def test_failed_decryption_cannot_sign_a_success_receipt(self):
        self.engine.verified = False
        status, response, _ = await request(self.service())
        self.assertEqual(status, 503)
        self.assertNotIn(b"x-vault-receipt-proof", response)
        self.assertEqual(self.trace, ["seal", "claim", "put", "restore", "verify"])

    async def test_cancellation_does_not_open_a_second_provider_slot(self):
        entered = Event()
        release = Event()
        original = self.transport.put

        def delayed(receipt, ciphertext):
            entered.set()
            if not release.wait(timeout=3):
                raise ValueError("synthetic test deadlock")
            return original(receipt, ciphertext)

        self.transport.put = delayed
        app = self.service()
        first = asyncio.create_task(request(app))
        self.assertTrue(await asyncio.to_thread(entered.wait, 2))
        try:
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            self.assertEqual((await request(app))[0], 429)
        finally:
            release.set()
        for _ in range(30):
            if not app.busy:
                break
            await asyncio.sleep(0.01)
        self.assertFalse(app.busy)
        self.assertEqual(self.trace, ["seal", "claim", "put", "restore", "verify"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
