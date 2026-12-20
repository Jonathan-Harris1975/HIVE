"""Synthetic owner workflow; real GnuPG detached signatures are tested by test_vault."""

import hashlib
import json
import time
import unittest

from owner_release import ExportDenied, ReleaseConfig, release
import vault


class TestOwnerRelease(unittest.TestCase):
    def setUp(self):
        self.now = int(time.time())
        self.blob = b"\x85encrypted fixture"
        self.sha = hashlib.sha256(self.blob).hexdigest()
        self.calls = []
        self.used = False
        self.config = ReleaseConfig("1" * 32, "owner-42", "A" * 40, None, None)
        self.permit = {"version": 1, "action": "export-ciphertext", "instance": self.config.instance,
                       "grant": "e" * 32, "issued_at": self.now - 1, "expires_at": self.now + 45,
                       "object_id": "b" * 32, "sha256": self.sha, "size_bytes": len(self.blob)}
        self.actor = self.config.owner_actor

    def verifier(self, _s, _k, fpr, raw, signature):
        self.calls.append("verify")
        if fpr != self.config.signing_fingerprint or signature != b"trusted signature":
            raise vault.Denied("no")

    def provenance(self, object_id):
        self.calls.append("provenance")
        if object_id != self.permit["object_id"]:
            return None
        return {"object_id": object_id, "sha256": self.sha, "size_bytes": len(self.blob)}

    def restore(self, _):
        self.calls.append("restore")
        return self.blob

    def claim(self, request):
        self.calls.append("claim")
        if self.used:
            return None
        self.used = True
        return {**{k: request[k] for k in ("instance", "grant", "object_id", "sha256", "size_bytes")},
                "claimed_at": self.now}

    def run_release(self, **changes):
        args = dict(config=self.config, verified_actor=self.actor, signed_permit=json.dumps(self.permit).encode(),
                    binary_signature=b"trusted signature", read_provenance=self.provenance,
                    restore_ciphertext=self.restore, consume_claim=self.claim,
                    verify_signature=self.verifier, clock=lambda: self.now)
        args.update(changes)
        return release(**args)

    def test_only_signed_claim_returns_exact_bytes(self):
        self.assertEqual(self.run_release(), self.blob)
        self.assertEqual(self.calls, ["verify", "provenance", "restore", "claim"])

    def test_non_owner_does_no_work(self):
        with self.assertRaises(ExportDenied):
            self.run_release(verified_actor="other")
        self.assertEqual(self.calls, [])

    def test_bad_signature_cannot_restore_or_claim(self):
        with self.assertRaises(ExportDenied):
            self.run_release(binary_signature=b"untrusted")
        self.assertEqual(self.calls, ["verify"])

    def test_expired_grant_cannot_restore_or_claim(self):
        self.permit.update(issued_at=self.now - 60, expires_at=self.now - 15)
        with self.assertRaises(ExportDenied):
            self.run_release()
        self.assertEqual(self.calls, [])

    def test_wrong_response_bytes_prevent_claim(self):
        with self.assertRaises(ExportDenied):
            self.run_release(restore_ciphertext=lambda _: self.blob[:-1] + b"x")
        self.assertEqual(self.calls, ["verify", "provenance"])

    def test_unregistered_object_has_no_provider_read_or_claim(self):
        with self.assertRaises(ExportDenied):
            self.run_release(read_provenance=lambda _: None)
        self.assertEqual(self.calls, ["verify"])

    def test_replay_cannot_release_twice(self):
        self.assertEqual(self.run_release(), self.blob)
        with self.assertRaises(ExportDenied):
            self.run_release()

    def test_ambiguous_receipt_prevents_release(self):
        def corrupt_receipt(q):
            return {**self.claim(q), "object_id": "9" * 32}
        with self.assertRaises(ExportDenied):
            self.run_release(consume_claim=corrupt_receipt)

    def test_expiry_after_claim_prevents_release(self):
        with self.assertRaises(ExportDenied):
            self.run_release(clock=lambda: self.now + 46)
        self.assertTrue(self.used)


if __name__ == "__main__":
    unittest.main()
