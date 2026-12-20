"""Synthetic crypto receipt attestation; no provisioned keys or provider calls."""

import base64
import json
import subprocess
import unittest

from browser_approval import ED25519_SPKI, openssl_verify
from crypto_service import CryptoService
from producer_receipt import verified_for_registration
from provenance_attestation import AttestationUnavailable, Attestor, openssl_with_memory, on_tmpfs
from test_crypto_service import Claims, Engine, FIXTURE, GATE, JOB, NOW, SEALED, Transport, request

KID = "fixture-provenance-key"


class ReceiptTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.der = subprocess.check_output(["/usr/bin/openssl", "genpkey", "-algorithm", "ED25519", "-outform", "DER"],
                                          stderr=subprocess.DEVNULL, timeout=5)
        public = openssl_with_memory(cls.der)
        assert public.startswith(ED25519_SPKI)
        cls.public = public[len(ED25519_SPKI):]

    def service(self, *, enabled=True, restore=SEALED):
        self.trace = []
        return CryptoService((GATE, Engine(self.trace), Transport(self.trace, restore), Claims(self.trace)),
                             lambda: NOW,
                             attestor=Attestor(self.der, GATE.instance, GATE.producer, KID) if enabled else None)

    async def test_real_ed25519_attestation_and_existing_producer_hmac_after_complete_custody(self):
        status, headers, body = await request(self.service())
        self.assertEqual(status, 201)
        self.assertEqual(self.trace, ["seal", "claim", "put", "restore", "verify"])
        proof = headers[b"x-vault-provenance-proof"].decode()
        hmac_proof = headers[b"x-vault-receipt-proof"].decode()
        self.assertEqual(verified_for_registration(GATE, JOB, GATE.request_proof(JOB, NOW, FIXTURE),
                                                   status, body, hmac_proof, proof), {"attestation": proof})
        head, claims, signature = proof.encode().split(b".")
        openssl_verify(self.public, head + b"." + claims, base64.urlsafe_b64decode(signature + b"=="))
        claim = json.loads(base64.urlsafe_b64decode(claims + b"=" * (-len(claims) % 4)))
        self.assertEqual(claim["object_id"], JOB)
        self.assertEqual(claim["producer"], GATE.producer)
        self.assertEqual(claim["exp"], NOW + 90)
        self.assertNotIn(FIXTURE, body)
        self.assertNotIn(FIXTURE, proof.encode())

    async def test_hmac_or_attestation_mismatch_never_reaches_registration(self):
        status, headers, body = await request(self.service())
        proof = headers[b"x-vault-provenance-proof"].decode()
        hmac_proof = headers[b"x-vault-receipt-proof"].decode()
        head, claims, sig = proof.split(".")
        edited = json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))
        edited["sha256"] = "d" * 64
        changed = ".".join((head, base64.urlsafe_b64encode(json.dumps(edited).encode()).rstrip(b"=").decode(), sig))
        for hmac_value, attestation in [("0"*64, proof), (hmac_proof, changed), (hmac_proof, "missing")]:
            with self.assertRaises(AttestationUnavailable):
                verified_for_registration(GATE, JOB, GATE.request_proof(JOB, NOW, FIXTURE), status,
                                           body, hmac_value, attestation)

    async def test_old_hmac_unchanged_when_disabled_and_no_attestation_for_failed_readback(self):
        status, headers, body = await request(self.service(enabled=False))
        self.assertEqual(status, 201)
        self.assertIn(b"x-vault-receipt-proof", headers)
        self.assertNotIn(b"x-vault-provenance-proof", headers)
        status, headers, _ = await request(self.service(restore=SEALED[:-1] + b"x"))
        self.assertEqual(status, 503)
        self.assertNotIn(b"x-vault-provenance-proof", headers)

    def test_protected_key_requires_deepest_ram_backed_mount(self):
        from pathlib import Path
        m = ("1 0 0:1 / / rw - overlay overlay rw\n"
             "2 1 0:2 / /dev/shm rw - tmpfs shm rw\n"
             "3 2 0:3 / /dev/shm/other rw - ext4 disk rw\n")
        self.assertTrue(on_tmpfs(Path("/dev/shm/vault/signer.pkcs8.der"), m))
        self.assertFalse(on_tmpfs(Path("/dev/shm/other/signer.pkcs8.der"), m))
        self.assertFalse(on_tmpfs(Path("/var/lib/vault/signer.pkcs8.der"), m))


if __name__ == "__main__":
    unittest.main(verbosity=2)
