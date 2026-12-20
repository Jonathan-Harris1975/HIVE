"""No live key or provider: strict Linux/fs, GnuPG and exec boundary fixtures."""

import base64
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from crypto_bootstrap import (
    ENABLE, MARKER, PRIMARY, PUBLIC_EXPORT, PUBLIC_HOME, RECIPIENT, SANDBOX_PROBE,
    SECRET_EXPORT, SECRET_HOME, BootstrapDenied, clean_env, mount_is_ram,
    no_visible_swap, prepare, serve, transfer_material,
)

MASTER = "1" * 40
ENC = "2" * 40
FAKE_PUBLIC_EXPORT = b"dummy-public-material"
FAKE_PRIVATE_EXPORT = b"dummy-private-material-no-credential"


def line(kind, fpr, capability=b"", marker=b"", trust=b"u", expiry=b""):
    cols = [b""] * 20
    cols[0], cols[1], cols[6], cols[11], cols[14] = kind, trust, expiry, capability, marker
    fp = [b""] * 12
    fp[0], fp[9] = b"fpr", fpr.encode("ascii")
    return b":".join(cols) + b"\n" + b":".join(fp) + b"\n"


class KeyBootstrapTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.parent = Path(tmp.name)
        self.root = self.parent / "bootstrap"
        self.root.mkdir(mode=0o700)
        self.proved = []
        self.events = []
        self.master = MASTER
        self.secret_primary_marker = b"#"
        self.secret_subkey_marker = b"+"
        self.public_has_secret = False
        self.env = {
            ENABLE: "1", PRIMARY: MASTER, RECIPIENT: ENC,
            PUBLIC_EXPORT: base64.b64encode(FAKE_PUBLIC_EXPORT).decode(),
            SECRET_EXPORT: base64.b64encode(FAKE_PRIVATE_EXPORT).decode(),
            "HIVE_VAULT_CRYPTO_SERVICE_ENABLED": "1",
            "HIVE_VAULT_INGESTION_CLAIM_TOKEN": "fixture-ingress-role",
            "HIVE_VAULT_BROWSER_APPROVAL_PUBLIC_KEY": "fixture-unneeded-when-owner-off",
            "INSTABOX_API_KEY": "fixture-never-copied",
            "UNRELATED_PRIVATE_SECRET": "fixture-never-copied",
            "PYTHONPATH": "/untrusted-extension",
        }

    def prove(self, path):
        self.proved.append(path.name)

    def gpg(self, ring, cmd, data=None):
        self.events.append((ring.name, cmd[0]))
        if cmd == ["--import"]:
            self.assertEqual(data, FAKE_PUBLIC_EXPORT if ring.name == "public" else FAKE_PRIVATE_EXPORT)
        elif cmd[-1] == "--list-keys":
            return line(b"pub", self.master, b"cEC") + line(b"sub", ENC, b"e")
        elif cmd[-1] == "--list-secret-keys":
            if ring.name == "public" and not self.public_has_secret:
                return b""
            return (line(b"sec", MASTER, b"cEC", self.secret_primary_marker)
                    + line(b"ssb", ENC, b"e", self.secret_subkey_marker))
        elif cmd[-1] == "--encrypt":
            self.assertEqual(data, SANDBOX_PROBE)
            return b"synthetic ciphertext probe"
        elif cmd[-1] == "--decrypt":
            return SANDBOX_PROBE
        return b""

    def prepare(self):
        return prepare(self.env, stage=lambda: (self.root, self.prove), runner=self.gpg)

    def test_only_approved_public_and_exact_decryption_subkey_spawns_serving_environment(self):
        root, homes, environ = self.prepare()
        self.assertEqual(root, self.root)
        self.assertEqual([h.name for h in homes], ["public", "decrypt"])
        self.assertEqual(self.proved, ["bootstrap", "public", "decrypt"])
        self.assertEqual(environ[PUBLIC_HOME], str(self.root / "public"))
        self.assertEqual(environ[SECRET_HOME], str(self.root / "decrypt"))
        self.assertEqual(environ[MARKER], "1")
        self.assertIn("HIVE_VAULT_INGESTION_CLAIM_TOKEN", environ)
        for field in (PUBLIC_EXPORT, SECRET_EXPORT, "INSTABOX_API_KEY", "UNRELATED_PRIVATE_SECRET",
                      "PYTHONPATH", "HIVE_VAULT_BROWSER_APPROVAL_PUBLIC_KEY"):
            self.assertNotIn(field, environ)

    def test_key_mismatch_no_serve(self):
        self.master = "3" * 40
        with self.assertRaises(BootstrapDenied):
            self.prepare()
        self.assertFalse(self.root.exists())

    def test_full_private_primary_or_public_ring_secret_rejected(self):
        self.secret_primary_marker = b"+"
        with self.assertRaises(BootstrapDenied):
            self.prepare()
        self.assertFalse(self.root.exists())
        self.root.mkdir(mode=0o700)
        self.secret_primary_marker = b"#"
        self.public_has_secret = True
        with self.assertRaises(BootstrapDenied):
            self.prepare()
        self.assertFalse(self.root.exists())

    def test_mandatory_fresh_ram_backing_and_no_visible_swap(self):
        mountinfo = ("1 0 0:1 / / rw - overlay overlay rw\n"
                     "2 1 0:2 / /dev/shm rw - tmpfs shm rw\n"
                     "3 2 0:3 / /dev/shm/private rw - ext4 storage rw\n")
        self.assertTrue(mount_is_ram(Path("/dev/shm/good"), mountinfo))
        self.assertFalse(mount_is_ram(Path("/dev/shm/private/key"), mountinfo))
        self.assertFalse(mount_is_ram(Path("/disk/gpg"), mountinfo))
        self.assertTrue(no_visible_swap("Filename Type Size Used Priority\n"))
        self.assertFalse(no_visible_swap("Filename Type Size Used Priority\n/var/swap file 10 0 -1\n"))
        self.assertFalse(no_visible_swap(""))

    def test_disabled_or_bad_transfer_prevents_import(self):
        self.env[ENABLE] = "0"
        with self.assertRaises(BootstrapDenied):
            self.prepare()
        self.assertEqual(self.events, [])
        with self.assertRaises(BootstrapDenied):
            transfer_material("bad or not canonical =")

    def test_serving_exit_stops_only_the_verified_fresh_homes(self):
        import crypto_bootstrap as bootstrap
        root = self.parent / (bootstrap.PREFIX + "fixture")
        pub, sec = root / "public", root / "decrypt"
        root.mkdir(mode=0o700)
        for home in (pub, sec):
            home.mkdir(mode=0o700)
        env = clean_env(self.env, pub, sec)
        with (patch.object(bootstrap, "SHM", self.parent), patch.object(bootstrap, "validate_base"),
              patch.object(bootstrap, "require_ram"), patch.object(bootstrap, "assert_keys"),
              patch.object(bootstrap, "cleanup") as clean,
              patch.dict(sys.modules, {"uvicorn": SimpleNamespace(run=lambda *a, **kw: None)})):
            serve(env)
            clean.assert_called_once_with(root, (pub, sec))

    def test_real_exec_replaces_initial_proc_environment_marker(self):
        incoming = {**os.environ, **self.env}
        clean = clean_env(incoming, self.root / "public", self.root / "decrypt")
        fixture = """
import json, os, sys
original = open('/proc/self/environ','rb').read()
assert b'HIVE_VAULT_GPG_SECRET_SUBKEY_EXPORT_B64=' in original
script = "x=open('/proc/self/environ','rb').read(); assert b'HIVE_VAULT_GPG_SECRET_SUBKEY_EXPORT_B64=' not in x; assert b'HIVE_VAULT_BOOTSTRAPPED=1' in x"
os.execve(sys.executable, [sys.executable, '-I', '-B', '-c', script], json.loads(sys.argv[1]))
"""
        # This argv carries only synthetic non-key settings. Production
        # exec receives its rebuilt environment directly, never via argv.
        import json
        proc = subprocess.run([sys.executable, "-I", "-B", "-c", fixture, json.dumps(clean)],
                              env=incoming, timeout=5, capture_output=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
