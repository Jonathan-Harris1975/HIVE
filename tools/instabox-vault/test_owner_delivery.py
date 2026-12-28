"""Actual private ASGI handoff with disposable Ed25519 and no live services."""

import asyncio
from dataclasses import replace
import json
import unittest
from unittest.mock import patch

import test_browser_approval as fixtures
from owner_delivery import PrivateOwnerDelivery, ROUTE, ServiceConfig, settings
from owner_delivery_evidence import EvidenceDenied, Record
from private_app import PrivateApp, app

DELIVERY = "e" * 32
TOKEN = "B" * 43
CANONICAL = json.dumps({"delivery_id": DELIVERY}, separators=(",", ":")).encode("ascii")


class RuntimeTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.BrowserReleaseTest.setUpClass()

    @classmethod
    def tearDownClass(cls):
        fixtures.BrowserReleaseTest.doClassCleanups()

    def setUp(self):
        self.fixture = fixtures.BrowserReleaseTest("test_real_ed25519_proof_and_durable_single_release")
        self.fixture.setUp()
        self.used_evidence = False
        self.proof = self.fixture.sign()
        self.trace = []
        self.cfg = ServiceConfig(TOKEN, self.fixture.config, self.fixture.policy,
                                 self, self, self, self.claim)
        self.release = PrivateOwnerDelivery(self.cfg, lambda: self.fixture.read_at)

    def consume(self, delivery_id):
        self.trace.append("evidence")
        if delivery_id != DELIVERY or self.used_evidence:
            raise EvidenceDenied("Synthetic no usable evidence")
        self.used_evidence = True
        return Record(self.fixture.context, self.fixture.manifest, self.proof, self.fixture.receipt)

    def read(self, object_id):
        self.trace.append("verified_provenance")
        return self.fixture.provenance(object_id)

    def restore(self, receipt):
        self.trace.append("restore")
        return self.fixture.restore(receipt)

    def claim(self, manifest):
        self.trace.append("consume_export_grant")
        return self.fixture.claim(manifest)

    async def request(self, target=None, *, path=ROUTE, method="POST", token=TOKEN,
                      body=CANONICAL, extra=(), query=b"", disconnect=False):
        messages = []
        reads = []
        chunks = [body[:3], body[3:]]

        async def receive():
            reads.append(True)
            return {"type": "http.request", "body": chunks.pop(0), "more_body": bool(chunks)}

        async def send(event):
            if disconnect and event["type"] == "http.response.body":
                raise ConnectionResetError("synthetic broker disconnected")
            messages.append(event)

        await (target or self.release)({
            "type": "http", "raw_path": path, "method": method, "query_string": query,
            "headers": [(b"authorization", ("Bearer " + token).encode()),
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()), *extra],
        }, receive, send)
        return messages, reads

    def test_broker_and_all_reverse_roles_must_be_independently_configured(self):
        env = {
            "HIVE_VAULT_PRIVATE_OWNER_DELIVERY_ENABLED": "1", "HIVE_VAULT_EXPORT_CLAIMS_ENABLED": "1",
            "HIVE_VAULT_INSTANCE": "a" * 32, "HIVE_VAULT_OWNER_ACTOR": "12345",
            "HIVE_VAULT_BROWSER_APPROVAL_ISSUER": "owner-issuer-fixture",
            "HIVE_VAULT_BROWSER_APPROVAL_AUDIENCE": "vault-audience-fixture",
            "HIVE_VAULT_BROWSER_APPROVAL_ORIGIN": "https://owner.example.invalid",
            "HIVE_VAULT_BROWSER_APPROVAL_KID": "fixture-key", "HIVE_VAULT_BROWSER_APPROVAL_PUBLIC_KEY": "e" * 64,
            "HIVE_VAULT_OWNER_DELIVERY_CALLER_TOKEN": "A" * 43, "HIVE_VAULT_TRANSPORT_CALLER_TOKEN": "B" * 43,
            "HIVE_VAULT_EXPORT_CALLER_TOKEN": "C" * 43, "HIVE_VAULT_DELIVERY_EVIDENCE_TOKEN": "D" * 43,
            "HIVE_VAULT_VERIFIED_PROVENANCE_TOKEN": "E" * 43,
            "HIVE_VAULT_DELIVERY_EVIDENCE_HOST": "hive-vault-delivery-evidence.example.invalid",
            "HIVE_VAULT_DELIVERY_EVIDENCE_ACCESS_ID": "1" * 32 + ".access",
            "HIVE_VAULT_DELIVERY_EVIDENCE_ACCESS_SECRET": "1" * 64,
            "HIVE_VAULT_VERIFIED_PROVENANCE_HOST": "hive-vault-provenance.example.invalid",
            "HIVE_VAULT_VERIFIED_PROVENANCE_ACCESS_ID": "2" * 32 + ".access",
            "HIVE_VAULT_VERIFIED_PROVENANCE_ACCESS_SECRET": "2" * 64,
            "HIVE_VAULT_EXPORT_CLAIM_HOST": "hive-vault-export-claim.example.invalid",
            "HIVE_VAULT_EXPORT_ACCESS_CLIENT_ID": "3" * 32 + ".access",
            "HIVE_VAULT_EXPORT_ACCESS_CLIENT_SECRET": "3" * 64,
        }
        with patch("owner_delivery.os.geteuid", return_value=1000):
            self.assertIsInstance(settings(env), ServiceConfig)
            from custody_client import SAGE_ENABLE, SAGE_HOST, SAGE_TOKEN
            sage = settings({**env, SAGE_ENABLE: "1", SAGE_TOKEN: "S" * 43})
            self.assertIsInstance(sage, ServiceConfig)
            self.assertEqual(sage.custody._host, SAGE_HOST)
            self.assertIsNone(settings({**env, SAGE_ENABLE: "1"}))
            self.assertIsNone(settings({**env, SAGE_ENABLE: "1", SAGE_TOKEN: "D" * 43}))
            self.assertIsNone(settings(dict(env, HIVE_VAULT_EXPORT_CLAIMS_ENABLED="0")))
            self.assertIsNone(settings(dict(env, HIVE_VAULT_PRIVATE_OWNER_DELIVERY_ENABLED="0")))
            self.assertIsNone(settings(dict(env, HIVE_VAULT_CRYPTO_CALLER_TOKEN="D" * 43)))
            self.assertIsNone(settings(dict(env, HIVE_VAULT_VERIFIED_PROVENANCE_ACCESS_SECRET="1" * 64)))
            self.assertIsNone(settings(dict(env, HIVE_VAULT_EXPORT_CLAIM_HOST="hive-vault-provenance.example.invalid")))

    async def test_integrated_mux_off_by_default(self):
        events, reads = await self.request(app)
        self.assertEqual(events[0]["status"], 404)
        self.assertEqual(reads, [])

    async def test_actual_entrypoint_emits_only_verified_ciphertext(self):
        async def no_fallback(*_):
            raise AssertionError("release must not dispatch to crypto ingress")
        events, _ = await self.request(PrivateApp(no_fallback, self.release))
        self.assertEqual(events[0]["status"], 200)
        headers = dict(events[0]["headers"])
        self.assertEqual(headers[b"x-vault-release-state"], b"claim-consumed")
        self.assertEqual(headers[b"x-vault-sha256"], self.fixture.receipt["sha256"].encode())
        self.assertEqual(headers[b"content-length"], str(len(self.fixture.cipher)).encode())
        self.assertEqual(headers[b"content-type"], b"application/octet-stream")
        self.assertNotIn(b"content-disposition", headers)
        self.assertNotIn(b"location", headers)
        self.assertTrue(self.fixture.used)
        self.assertEqual(events[-1]["body"], self.fixture.cipher)
        self.assertNotIn(self.proof.encode(), events[-1]["body"])
        self.assertEqual(self.trace, ["evidence", "verified_provenance", "restore", "consume_export_grant"])

    async def test_wrong_auth_bad_framing_and_non_private_shape_do_no_provider_work(self):
        for kwargs, status, read in [
            ({"token": "Q" * 43}, 401, False),
            ({"path": b"/v1/direct-download"}, 404, False),
            ({"query": b"delivery_id=x"}, 404, False),
            ({"method": "GET"}, 404, False),
            ({"extra": [(b"authorization", b"Bearer another")]}, 400, False),
            ({"extra": [(b"range", b"bytes=0-1")]}, 400, False),
            ({"body": b'{"delivery_id":"x","approval_jws":"forged"}'}, 400, True),
            ({"body": b'{"delivery_id":"x","delivery_id":"y"}'}, 400, True),
        ]:
            with self.subTest(status=status, opts=kwargs):
                events, reads = await self.request(**kwargs)
                self.assertEqual(events[0]["status"], status)
                self.assertEqual(bool(reads), read)
        self.assertEqual(self.trace, [])

    async def test_bad_proof_no_provenance_or_custody(self):
        self.proof = self.fixture.sign(key=self.fixture.other)
        events, _ = await self.request()
        self.assertEqual(events[0]["status"], 503)
        self.assertEqual(self.trace, ["evidence"])
        self.assertFalse(self.fixture.used)

    async def test_broker_custody_hint_not_enough_without_independent_provenance(self):
        other = type("Verifier", (), {"read": lambda _, __: None})()
        events, _ = await self.request(PrivateOwnerDelivery(replace(self.cfg, provenance=other)))
        self.assertEqual(events[0]["status"], 503)
        self.assertEqual(self.trace, ["evidence"])
        self.assertFalse(self.fixture.used)

    async def test_readback_mismatch_never_consumes_export_grant(self):
        broken = type("Custody", (), {"restore": lambda _, __: self.fixture.cipher[:-1] + b"X"})()
        events, _ = await self.request(PrivateOwnerDelivery(replace(self.cfg, custody=broken)))
        self.assertEqual(events[0]["status"], 503)
        self.assertFalse(self.fixture.used)

    async def test_used_evidence_replay_denies_after_runtime_restart(self):
        self.assertEqual((await self.request())[0][0]["status"], 200)
        restarted = PrivateOwnerDelivery(self.cfg)
        events, _ = await self.request(restarted)
        self.assertEqual(events[0]["status"], 503)
        self.assertEqual(self.trace.count("evidence"), 2)
        self.assertEqual(self.trace.count("restore"), 1)
        self.assertEqual(self.trace.count("consume_export_grant"), 1)

    async def test_durable_claim_unavailable_never_sends_ciphertext(self):
        cfg = replace(self.cfg, consume_claim=lambda _: None)
        events, _ = await self.request(PrivateOwnerDelivery(cfg))
        self.assertEqual(events[0]["status"], 503)
        self.assertNotIn(self.fixture.cipher, events[-1]["body"])

    async def test_disconnected_response_does_not_imply_delivery_or_roll_back_claim(self):
        events, _ = await self.request(disconnect=True)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["status"], 200)
        self.assertTrue(self.fixture.used)
        self.assertEqual((await self.request())[0][0]["status"], 503)
        self.assertEqual(self.trace.count("consume_export_grant"), 1)

    async def test_expired_between_claim_and_send_never_emits_ciphertext(self):
        original = self.release.process

        def slow(delivery):
            result = original(delivery)
            self.fixture.read_at = self.fixture.now + 45
            return result

        self.release.process = slow
        events, _ = await self.request()
        self.assertEqual(events[0]["status"], 503)
        self.assertTrue(self.fixture.used)
        self.assertNotIn(self.fixture.cipher, events[-1]["body"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
