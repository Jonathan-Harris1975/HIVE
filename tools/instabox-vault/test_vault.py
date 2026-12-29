"""Black-box CLI tests with temporary keys and synthetic inputs only."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest

import instabox_transport as ib

HERE = Path(__file__).resolve().parent
GPG = "/usr/bin/gpg"
INSTANCE = "4" * 32
DUMMY = b"HIVE GnuPG integration test; dummy bytes only."


def private_write(path, data):
    path.write_bytes(data)
    path.chmod(0o600)
    return path


def tool(home, *extra, input_bytes=None):
    completed = subprocess.run(
        [GPG, "--no-options", "--batch", "--homedir", str(home),
         "--pinentry-mode", "loopback", "--passphrase", "", *extra],
        input=input_bytes, capture_output=True, timeout=30, check=False,
    )
    if completed.returncode:
        raise AssertionError("synthetic GnuPG setup operation failed")
    return completed.stdout


def key(home, uid, purpose):
    home.mkdir(mode=0o700)
    tool(home, "--quick-generate-key", uid, "ed25519" if purpose == "sign" else "cv25519", purpose, "1d")
    listing = tool(home, "--with-colons", "--list-keys")
    return next(row.split(b":")[9].decode("ascii") for row in listing.splitlines()
                if row.startswith(b"fpr:"))


@unittest.skipUnless(os.geteuid() != 0 and shutil.which(GPG), "needs GnuPG and an unprivileged POSIX uid")
class VaultCli(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="hive-vault-")
        cls.addClassCleanup(cls.temp.cleanup)
        cls.base = Path(cls.temp.name)
        cls.owner = cls.base / "owner"
        cls.wrong = cls.base / "wrong"
        cls.secret = cls.base / "decrypt"
        cls.verify = cls.base / "verify"
        cls.seal = cls.base / "seal"
        cls.fingerprint = key(cls.owner, "Dummy Owner <dummy-owner@example.invalid>", "sign")
        cls.wrong_fingerprint = key(cls.wrong, "Dummy Other <dummy-other@example.invalid>", "sign")
        cls.secret.mkdir(mode=0o700)
        tool(cls.secret, "--quick-generate-key", "Dummy Recipient <recipient@example.invalid>", "ed25519", "cert", "1d")
        listing = tool(cls.secret, "--with-colons", "--list-keys")
        primary = next(row.split(b":")[9].decode("ascii") for row in listing.splitlines()
                       if row.startswith(b"fpr:"))
        tool(cls.secret, "--quick-add-key", primary, "cv25519", "encrypt", "1d")
        listing = tool(cls.secret, "--with-colons", "--with-subkey-fingerprint", "--list-keys")
        cls.recipient = [row.split(b":")[9].decode("ascii") for row in listing.splitlines()
                         if row.startswith(b"fpr:")][-1]
        cls.seal.mkdir(mode=0o700)
        tool(cls.seal, "--import", input_bytes=tool(cls.secret, "--export"))
        cls.verify.mkdir(mode=0o700)
        tool(cls.verify, "--import", input_bytes=tool(cls.owner, "--export") + tool(cls.wrong, "--export"))
        for home in (cls.owner, cls.wrong, cls.secret, cls.verify, cls.seal):
            cls.addClassCleanup(subprocess.run, ["/usr/bin/gpgconf", "--homedir", str(home), "--kill", "gpg-agent"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3, check=False)

    def setUp(self):
        workspace = tempfile.TemporaryDirectory(prefix="case-", dir=self.base)
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        for name in ("objects", "used", "exports"):
            (self.root / name).mkdir(mode=0o700)
        private_write(self.root / "fixture", DUMMY)
        self.info = self.ok("seal", "--input", self.root / "fixture")
        self.object_id = self.info["object_id"]
        self.object_args = ("--object-id", self.object_id)
        self.scope = self.object_args
        self.object_path = self.root / "objects" / (self.object_id + ".gpg")
        self.export_path = self.root / "exports" / (self.object_id + ".gpg")

    def cli(self, *args, enabled=True, role=None, decrypt_home=None, root=None):
        expected_role = {"seal": "seal", "verify-decryption": "verify",
                         "export-request": "export", "export": "export"}[args[0]]
        env = {**os.environ, "HIVE_VAULT_ENABLED": "1" if enabled else "0",
               "HIVE_VAULT_ROLE": role or expected_role,
               "HIVE_VAULT_ROOT": str(root or self.root),
               "HIVE_VAULT_INSTANCE": INSTANCE,
               "HIVE_VAULT_ENCRYPTION_KEYRING": str(self.seal),
               "HIVE_VAULT_ENCRYPTION_FINGERPRINT": self.recipient,
               "HIVE_VAULT_DECRYPTION_KEYRING": str(decrypt_home or self.secret),
               "HIVE_VAULT_OWNER_PUBLIC_KEYRING": str(self.verify),
               "HIVE_VAULT_OWNER_SIGNING_FINGERPRINT": self.fingerprint}
        return subprocess.run(
            [sys.executable, str(HERE / "vault.py"), *map(str, args)],
            capture_output=True, timeout=15, check=False, env=env,
        )

    def ok(self, *args, **kwargs):
        r = self.cli(*args, **kwargs)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(DUMMY, r.stdout + r.stderr)
        return json.loads(r.stdout)

    def deny(self, r):
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(r.stdout, b"")
        self.assertNotIn(DUMMY, r.stderr)
        self.assertFalse(self.export_path.exists())

    def signed(self, permit=None, by=None, *, textmode=False):
        if permit is None:
            permit = self.ok("export-request", *self.scope)
        body = private_write(self.root / "permit", json.dumps(permit).encode("utf-8"))
        mode = "--textmode" if textmode else "--no-textmode"
        sig = private_write(self.root / "signature",
                            tool(by or self.owner, mode, "--output", "-", "--detach-sign", str(body)))
        return ("--permit", body, "--signature", sig)

    def test_real_round_trip_public_key_only_to_seal_and_real_private_key_to_verify(self):
        ciphertext = self.object_path.read_bytes()
        self.assertNotIn(DUMMY, ciphertext)
        self.assertEqual(hashlib.sha256(ciphertext).hexdigest(), self.info["sha256"])
        self.assertEqual(tool(self.secret, "--decrypt", input_bytes=ciphertext), DUMMY)
        _, = self.root.joinpath("objects").iterdir()
        self.assertEqual(self.ok("verify-decryption", *self.object_args)["status"],
                         "decryption_verified")
        self.deny(self.cli("verify-decryption", *self.object_args, decrypt_home=self.seal))
        self.deny(self.cli("verify-decryption", *self.object_args, enabled=False))

    def test_ciphertext_export_exact_mode_readback_and_replay_after_handoff_removal(self):
        approval = self.signed()
        self.assertEqual(self.ok("export", *self.scope, *approval)["status"], "ciphertext_export_staged")
        self.assertEqual(stat.S_IMODE(self.export_path.stat().st_mode), 0o600)
        self.assertEqual(self.export_path.read_bytes(), self.object_path.read_bytes())
        self.export_path.unlink()
        self.deny(self.cli("export", *self.scope, *approval))

    def test_signature_from_other_known_key_denied(self):
        self.deny(self.cli("export", *self.scope, *self.signed(by=self.wrong)))

    def test_text_mode_signature_from_correct_owner_is_denied(self):
        self.deny(self.cli("export", *self.scope, *self.signed(textmode=True)))

    def test_modified_signature_or_manifest_denied(self):
        approval = self.signed()
        manifest = self.root / "permit"
        private_write(manifest, manifest.read_bytes() + b" ")
        self.deny(self.cli("export", *self.scope, *approval))

    def test_expired_approval_and_wrong_instance_denied(self):
        permit = self.ok("export-request", *self.scope)
        old = dict(permit, issued_at=int(time.time()) - 700, expires_at=int(time.time()) - 100)
        self.deny(self.cli("export", *self.scope, *self.signed(permit=old)))
        self.deny(self.cli("export", *self.scope, *self.signed(permit=dict(permit, instance="5" * 32))))

    def test_changed_ciphertext_denied_by_approval_and_gnupg(self):
        approval = self.signed()
        data = bytearray(self.object_path.read_bytes())
        data[-1] ^= 1
        private_write(self.object_path, data)
        self.deny(self.cli("export", *self.scope, *approval))
        self.deny(self.cli("verify-decryption", *self.object_args))

    def test_request_cannot_override_deployment_scope_or_approver(self):
        approval = self.signed()
        self.deny(self.cli("export", *self.scope, *approval,
                           "--owner-fingerprint", self.wrong_fingerprint))
        self.deny(self.cli("export", *self.scope, *approval, role="seal"))

    def test_actual_gpg_bytes_pass_adapter_round_trip_and_restore_in_separate_root(self):
        remote = self.root / "synthetic-provider"
        target = self.root / "restored"
        target.mkdir(mode=0o700)
        (target / "objects").mkdir(mode=0o700)
        obj = self.object_path.name

        def invoke(args, data=None):
            if args[0] == "get":
                self.assertEqual(args, ["get", machine, "--json"])
                self.assertIsNone(data)
                return json.dumps({"id": machine, "free": True, "state": "running",
                                   "desiredState": "running"}).encode()
            if args[0] == "cp":
                private_write(Path(args[2]), (remote / obj).read_bytes())
                return b""
            if args[0] != "exec":
                raise AssertionError("unexpected fixture transport command")
            return subprocess.check_output([sys.executable, "-I", "-B", "-c", args[10],
                                            str(remote), *args[12:]], input=data,
                                           stderr=subprocess.DEVNULL)

        raw = json.dumps(self.info).encode("utf-8")
        machine = "m_abcdefghijklmnop"
        stored = ib.run("store", self.root / "objects", machine, raw, invoke)
        restored = ib.run("restore-internal", target / "objects", machine, raw, invoke)
        self.assertEqual(stored["status"], "stored")
        self.assertEqual(restored["status"], "restored_internal")
        self.assertEqual((target / "objects" / obj).read_bytes(), self.object_path.read_bytes())
        self.assertEqual(self.ok("verify-decryption", *self.object_args,
                                 root=target)["status"], "decryption_verified")

    def test_real_gnupg_through_private_crypto_ingress(self):
        import asyncio
        import crypto_service as cs
        from test_crypto_service import FIXTURE, GATE, JOB, NOW, request

        original = self
        events = []

        class Claims:
            def claim(self, instance, job, issued, digest, size):
                original.assertEqual((instance, job, issued), (GATE.instance, JOB, NOW))
                events.append(("claimed", digest, size))
                return True

        class Transport:
            sealed = None

            def put(self, descriptor, sealed):
                original.assertNotIn(FIXTURE, sealed)
                original.assertEqual((descriptor["sha256"], len(sealed)), events[0][1:])
                self.sealed = sealed
                events.append("put")
                return {**descriptor, "status": "stored"}

            def restore(self, descriptor):
                original.assertEqual(descriptor["object_id"], JOB)
                events.append("restore")
                return self.sealed

        transport = Transport()
        app = cs.CryptoService((GATE, cs.VaultEngine(self.seal, self.secret, self.recipient),
                                transport, Claims()), lambda: NOW)
        status, headers, result = asyncio.run(request(app))
        self.assertEqual(status, 201)
        self.assertEqual(events[1:], ["put", "restore"])
        self.assertNotIn(FIXTURE, result)
        self.assertEqual(tool(self.secret, "--decrypt", input_bytes=transport.sealed), FIXTURE)
        self.assertIn(b"x-vault-receipt-proof", headers)

    def test_real_gnupg_eight_mib_ingress_limit(self):
        import asyncio
        import crypto_service as cs
        from test_crypto_service import GATE, JOB, NOW, request

        payload = (b"Eight MiB synthetic acceptance fixture; no real data.\n" * 200000)[:cs.MAX_INPUT]
        self.assertEqual(len(payload), 8 * 1024 * 1024)
        digest = hashlib.sha256(payload).hexdigest()
        events = []

        class Claims:
            def claim(self, instance, job, timestamp, digest_hex, size):
                events.append(("claim", instance, job, timestamp, digest_hex, size))
                return True

        class Custody:
            recorded = None

            def put(self, receipt, sealed):
                self.recorded = sealed
                events.append("store")
                return {**receipt, "status": "stored"}

            def restore(self, receipt):
                events.append("restore")
                return self.recorded

        custody = Custody()
        app = cs.CryptoService((GATE, cs.VaultEngine(self.seal, self.secret, self.recipient),
                                custody, Claims()), lambda: NOW)
        too_large = asyncio.run(request(app, payload=payload + b"x"))
        self.assertEqual(too_large[0], 400)
        self.assertEqual(events, [])
        status, headers, response = asyncio.run(request(app, payload=payload))
        self.assertEqual(status, 201)
        self.assertEqual(len(events), 3)
        self.assertEqual(events[0], ("claim", GATE.instance, JOB, NOW,
                                      hashlib.sha256(custody.recorded).hexdigest(), len(custody.recorded)))
        self.assertEqual(events[1:], ["store", "restore"])
        self.assertNotIn(b"synthetic acceptance fixture", response)
        self.assertIn(b"x-vault-receipt-proof", headers)
        clear = tool(self.secret, "--decrypt", input_bytes=custody.recorded)
        self.assertEqual((len(clear), hashlib.sha256(clear).hexdigest()), (len(payload), digest))

    def test_same_approval_concurrency_allows_only_one(self):
        approval = self.signed()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.cli("export", *self.scope, *approval), range(2)))
        self.assertEqual(sorted(r.returncode for r in results), [0, 1])
        self.assertEqual(len(list((self.root / "used").iterdir())), 1)
        self.assertEqual(self.export_path.read_bytes(), self.object_path.read_bytes())

    def test_symlink_objects_and_traversal_denied(self):
        approval = self.signed()
        renamed = self.object_path.with_suffix(".other")
        self.object_path.rename(renamed)
        self.object_path.symlink_to(renamed)
        self.deny(self.cli("export", *self.scope, *approval))
        self.deny(self.cli("export-request", "--object-id", "../not-an-object"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
