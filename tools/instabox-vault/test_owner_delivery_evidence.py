"""Wire fixtures only: broker and provenance never contact the network."""

import base64
from email.message import Message
import io
import unittest

from owner_delivery_evidence import DeliveryEvidence, EvidenceDenied, MetadataClient, VerifiedProvenance, exchange
from ingestion_claims import json_bytes

ID = "a" * 32
OBJECT = "b" * 32
DELIVERY = "c" * 32
TOKEN = "Q" * 43
ACCESS = "d" * 32 + ".access"
SECRET = "e" * 64
CIPHERTEXT = {"object_id": OBJECT, "sha256": "f" * 64, "size_bytes": 214}
MANIFEST = b'{"opaque":"exact byte fixture"}\n'
RECORD = {"delivery_id": DELIVERY, "manifest_b64": base64.urlsafe_b64encode(MANIFEST).rstrip(b"=").decode(),
          "approval_proof": "fixture.internal.proof", "context": {"actor": "2026", "origin": "https://owner.example.invalid",
          "nonce": "Q" * 43, "verified_at": 100}, "custody": {"instance": ID, **CIPHERTEXT}}


class ClientTests(unittest.TestCase):
    def setup_client(self, role, raw):
        self.calls = []

        def invoke(*args):
            self.calls.append(args)
            return raw

        prefix = "hive-vault-delivery-evidence" if role == "delivery" else "hive-vault-provenance"
        return MetadataClient(role, prefix + ".example.invalid", TOKEN, ACCESS, SECRET, fetch=invoke)

    def test_expected_nested_record_preserves_exact_manifest(self):
        api = DeliveryEvidence(self.setup_client("delivery", json_bytes(RECORD)), ID)
        result = api.consume(DELIVERY)
        self.assertEqual(result.signed_permit, MANIFEST)
        self.assertEqual(result.approval_proof, RECORD["approval_proof"])
        self.assertEqual(result.context.actor, "2026")
        self.assertEqual(result.custody, CIPHERTEXT)
        self.assertEqual(self.calls[0][:2], ("hive-vault-delivery-evidence.example.invalid",
                                           "/v1/owner-delivery-evidence/consume"))
        self.assertEqual(self.calls[0][-2], json_bytes({"delivery_id": DELIVERY, "instance": ID}))

    def test_no_wrong_delivery_instance_malformed_record_or_noncanonical_metadata(self):
        cases = [json_bytes(dict(RECORD, delivery_id="c"*31+"e")),
                 json_bytes(dict(RECORD, custody=dict(RECORD["custody"], instance="8"*32))),
                 json_bytes(dict(RECORD, manifest_b64=RECORD["manifest_b64"]+"=")),
                 json_bytes(dict(RECORD, extra="unsolicited")),
                 b" " + json_bytes(RECORD),
                 json_bytes(RECORD).replace(b'"delivery_id"', b'"delivery_id":"bogus","delivery_id"')]
        for body in cases:
            with self.assertRaises(EvidenceDenied):
                DeliveryEvidence(self.setup_client("delivery", body), ID).consume(DELIVERY)
            self.assertEqual(len(self.calls), 1)

    def test_planned_receipt_cannot_replace_verified_provenance(self):
        record = {"instance": ID, **CIPHERTEXT, "status": "verified"}
        result = VerifiedProvenance(self.setup_client("provenance", json_bytes(record)), ID).read(OBJECT)
        self.assertEqual(result, CIPHERTEXT)
        self.assertEqual(self.calls[0][-2], json_bytes({"object_id": OBJECT, "instance": ID}))
        with self.assertRaises(EvidenceDenied):
            VerifiedProvenance(self.setup_client("provenance", json_bytes(dict(record, status="planned"))), ID).read(OBJECT)

    def test_current_access_secret_is_accepted_without_relaxing_header_validation(self):
        for role in ("delivery", "provenance"):
            host = ("hive-vault-delivery-evidence" if role == "delivery"
                    else "hive-vault-provenance") + ".example.invalid"
            for secret in ("aB_9-z" * 9, SECRET):
                client = MetadataClient(role, host, TOKEN, ACCESS, secret)
                self.assertEqual(client.access_secret, secret)
            for secret in ("A" * 53, "A" * 55, "G" * 64, "a" * 53 + "\r"):
                with self.assertRaises(EvidenceDenied):
                    MetadataClient(role, host, TOKEN, ACCESS, secret)

    def test_cross_role_hosts_denied_without_any_request(self):
        with self.assertRaises(EvidenceDenied):
            MetadataClient("delivery", "hive-vault-provenance.example.invalid", TOKEN, ACCESS, SECRET)

    def test_one_https_attempt_and_no_redirect_or_encoded_response(self):
        class Resp:
            def __init__(self, status, extra):
                self.status = status
                self.content = io.BytesIO(b"{}")
                self.headers = Message()
                for k, v in [("Content-Type", "application/json"), ("Content-Length", "2"),
                             ("Cache-Control", "no-store"), *extra]:
                    self.headers[k] = v

            def read1(self, length):
                return self.content.read(length)

            def close(self):
                pass

        class TLS:
            def __init__(self, response):
                self.calls = []
                self.response = response
                self.sock = self
                self.closed = False

            def connect(self):
                pass

            def settimeout(self, time):
                assert 0 < time <= 8

            def request(self, *args, **kwargs):
                self.calls.append((args, kwargs))

            def getresponse(self):
                return self.response

            def close(self):
                self.closed = True

        for status, extra, ok in [(200, [], True), (302, [], False), (409, [], False),
                                  (200, [("Content-Encoding", "gzip")], False),
                                  (200, [("Cache-Control", "public")], False)]:
            peer = TLS(Resp(status, extra))
            args = ("hive-vault-delivery-evidence.example.invalid", "/v1/owner-delivery-evidence/consume",
                    TOKEN, ACCESS, SECRET, b"{}", 128)
            if ok:
                self.assertEqual(exchange(*args, connect=lambda *a, **k: peer), b"{}")
            else:
                with self.assertRaises(EvidenceDenied):
                    exchange(*args, connect=lambda *a, **k: peer)
            self.assertEqual(len(peer.calls), 1)
            self.assertTrue(peer.closed)
            self.assertIn("CF-Access-Client-Secret", peer.calls[0][1]["headers"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
