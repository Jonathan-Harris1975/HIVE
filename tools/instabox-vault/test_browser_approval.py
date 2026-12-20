"""Browser release with real disposable Ed25519 fixtures and stub custody/ledger."""

import base64
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

from browser_approval import BrowserOwnerContext, BrowserPolicy, ED25519_SPKI, TYPE
from owner_release import ExportDenied, ReleaseConfig, release_browser


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def compact(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode("ascii")


class BrowserReleaseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(prefix="vault-jws-fixture-")
        cls.addClassCleanup(temp.cleanup)
        cls.path = Path(temp.name)
        cls.good = cls.path / "disposable-owner.pem"
        cls.other = cls.path / "disposable-wrong-owner.pem"
        for key in (cls.good, cls.other):
            subprocess.run(["/usr/bin/openssl", "genpkey", "-algorithm", "ED25519", "-out", str(key)],
                           check=True, capture_output=True, timeout=5)
        public = subprocess.check_output(
            ["/usr/bin/openssl", "pkey", "-in", str(cls.good), "-pubout", "-outform", "DER"],
            stderr=subprocess.DEVNULL, timeout=5)
        assert public.startswith(ED25519_SPKI) and len(public) == len(ED25519_SPKI) + 32
        cls.public = public[len(ED25519_SPKI):]

    def setUp(self):
        self.now = int(time.time())
        self.read_at = self.now
        self.actor = "1262518900"
        self.origin = "https://owner-vault.example.invalid"
        self.context = BrowserOwnerContext(self.actor, self.origin, b64(b"A" * 32).decode(), self.now - 2)
        self.policy = BrowserPolicy("https://issuer.example.invalid", "vault-fixture", self.origin,
                                    "vault-browser-fixture", self.public)
        self.config = ReleaseConfig("1" * 32, self.actor, "", None, None)
        self.cipher = b"\x85only encrypted synthetic fixture"
        self.receipt = {"object_id": "2" * 32, "sha256": hashlib.sha256(self.cipher).hexdigest(),
                        "size_bytes": len(self.cipher)}
        self.grant = {"version": 1, "action": "export-ciphertext", "instance": self.config.instance,
                      "grant": "3" * 32, "issued_at": self.now - 4, "expires_at": self.now + 100,
                      **self.receipt}
        self.manifest = compact(self.grant)
        self.used = False
        self.trace = []

    def sign(self, *, header=None, payload=None, raw_header=None, raw_payload=None, key=None):
        fixed_header = {"alg": "EdDSA", "kid": self.policy.key_id, "typ": TYPE}
        claims = {"iss": self.policy.issuer, "aud": self.policy.audience,
                  "sub": self.actor, "nonce": self.context.nonce,
                  "iat": self.now - 1, "nbf": self.now - 1, "exp": self.now + 45,
                  "manifest_sha256": hashlib.sha256(self.manifest).hexdigest(),
                  **{name: self.grant[name] for name in ("instance", "grant", "object_id", "sha256",
                                                       "size_bytes", "action")}}
        raw_header = raw_header if raw_header is not None else compact({**fixed_header, **(header or {})})
        raw_payload = raw_payload if raw_payload is not None else compact({**claims, **(payload or {})})
        message = b64(raw_header) + b"." + b64(raw_payload)
        with tempfile.NamedTemporaryFile(dir=self.path) as f:
            f.write(message)
            f.flush()
            signature = subprocess.check_output(
                ["/usr/bin/openssl", "pkeyutl", "-sign", "-rawin", "-inkey", str(key or self.good), "-in", f.name],
                stderr=subprocess.DEVNULL, timeout=5)
        return (message + b"." + b64(signature)).decode("ascii")

    def provenance(self, obj):
        self.trace.append("provenance")
        return self.receipt if obj == self.receipt["object_id"] else None

    def restore(self, requested):
        self.trace.append("restore")
        self.assertEqual(requested, self.receipt)
        return self.cipher

    def claim(self, request):
        self.trace.append("claim")
        if self.used:
            return None
        self.used = True
        return {**{key: request[key] for key in ("instance", "grant", "object_id", "sha256", "size_bytes")},
                "claimed_at": self.read_at}

    def run_release(self, proof=None, **kwargs):
        args = {"config": self.config, "browser_policy": self.policy, "owner_context": self.context,
                "signed_permit": self.manifest, "approval_jws": self.sign() if proof is None else proof,
                "read_provenance": self.provenance, "restore_ciphertext": self.restore,
                "consume_claim": self.claim, "clock": lambda: self.read_at}
        args.update(kwargs)
        return release_browser(**args)

    def test_real_ed25519_proof_and_durable_single_release(self):
        proof = self.sign()
        self.assertEqual(self.run_release(proof), self.cipher)
        self.assertEqual(self.trace, ["provenance", "restore", "claim"])
        with self.assertRaises(ExportDenied):
            self.run_release(proof)
        self.assertEqual(self.trace.count("claim"), 2)
        self.assertTrue(self.used)

    def test_forged_browser_context_is_not_accepted_from_untyped_input(self):
        for context in ({"actor": self.actor, "origin": self.origin, "nonce": self.context.nonce,
                         "verified_at": self.now},
                        replace(self.context, actor="777"),
                        replace(self.context, origin="https://file-chat.example.invalid"),
                        replace(self.context, nonce=b64(b"B" * 32).decode()),
                        replace(self.context, verified_at=self.now - 90)):
            with self.subTest(context=type(context)):
                with self.assertRaises(ExportDenied):
                    self.run_release(owner_context=context)
        self.assertEqual(self.trace, [])

    def test_no_portable_manifest_or_widened_scope(self):
        bits = {
            "instance": "4" * 32, "grant": "5" * 32, "object_id": "6" * 32,
            "sha256": "a" * 64, "size_bytes": len(self.cipher) + 1,
            "action": "plaintext", "aud": "chat", "iss": "https://else.example.invalid",
            "sub": "987", "nonce": b64(b"C" * 32).decode(), "manifest_sha256": "b" * 64,
        }
        for field, value in bits.items():
            with self.subTest(field=field):
                with self.assertRaises(ExportDenied):
                    self.run_release(self.sign(payload={field: value}))
        with self.assertRaises(ExportDenied):
            self.run_release(self.sign(), signed_permit=self.manifest + b"\n")
        self.assertEqual(self.trace, [])

    def test_signature_is_exact_and_pinned_algorithm_or_key_cannot_be_overridden(self):
        for proof in (self.sign(key=self.other), self.sign(header={"alg": "none"}),
                      self.sign(header={"kid": "caller-selected-key"}),
                      self.sign(header={"jwk": {"kty": "OKP"}}),
                      self.sign(header={"crit": ["b64"], "b64": False}),
                      self.sign(raw_header=b'{"alg":"EdDSA","alg":"EdDSA"}'),
                      self.sign(raw_payload=b'{"sub":"x","sub":"y"}'),
                      self.sign() + "=", "bad"):
            with self.assertRaises(ExportDenied):
                self.run_release(proof)
        self.assertEqual(self.trace, [])

    def test_expired_future_stale_or_unbound_time_denied(self):
        for overrides in ({"exp": self.now}, {"nbf": self.now + 1}, {"iat": self.now + 1},
                          {"exp": self.now + 89}, {"iat": self.now - 3}, {"iat": True}):
            with self.subTest(overrides=overrides):
                with self.assertRaises(ExportDenied):
                    self.run_release(self.sign(payload=overrides))
        self.assertEqual(self.trace, [])

    def test_unverified_provenance_never_reads_storage(self):
        with self.assertRaises(ExportDenied):
            self.run_release(read_provenance=lambda _: dict(self.receipt, size_bytes=len(self.cipher) + 1))
        self.assertEqual(self.trace, [])

    def test_expiry_during_provenance_lookup_never_reads_provider(self):
        def slow_provenance(obj):
            result = self.provenance(obj)
            self.read_at = self.now + 45
            return result
        with self.assertRaises(ExportDenied):
            self.run_release(read_provenance=slow_provenance)
        self.assertEqual(self.trace, ["provenance"])

    def test_expiry_during_custody_restore_cannot_consume_or_return(self):
        def slow_restore(receipt):
            encrypted = self.restore(receipt)
            self.read_at = self.now + 45
            return encrypted
        with self.assertRaises(ExportDenied):
            self.run_release(restore_ciphertext=slow_restore)
        self.assertEqual(self.trace, ["provenance", "restore"])
        self.assertFalse(self.used)

    def test_expiry_after_remote_consume_never_reissues_file(self):
        def slow_consume(grant):
            receipt = self.claim(grant)
            self.read_at = self.now + 45
            return receipt
        with self.assertRaises(ExportDenied):
            self.run_release(consume_claim=slow_consume)
        self.assertEqual(self.trace, ["provenance", "restore", "claim"])
        self.assertTrue(self.used)

    def test_ledger_timestamp_before_browser_authority_cannot_release(self):
        def wrong_time(grant):
            return dict(self.claim(grant), claimed_at=self.now - 2)
        with self.assertRaises(ExportDenied):
            self.run_release(consume_claim=wrong_time)


if __name__ == "__main__":
    unittest.main(verbosity=2)
