"""Real local GnuPG fixture for the independent bootstrap packaging candidate."""

import base64
from pathlib import Path
import tempfile
import unittest

import test_vault as vault_fixture
from crypto_bootstrap import (
    ENABLE, PRIMARY, PUBLIC_EXPORT, PUBLIC_HOME, RECIPIENT, SECRET_EXPORT, SECRET_HOME,
    BootstrapDenied, cleanup, prepare,
)


def b64(data):
    return base64.b64encode(data).decode("ascii")


class RealBootstrapTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        vault_fixture.VaultCli.setUpClass()
        cls.keys = vault_fixture.VaultCli
        listed = vault_fixture.tool(cls.keys.secret, "--with-colons", "--list-keys")
        cls.primary = next(line.split(b":")[9].decode("ascii") for line in listed.splitlines()
                           if line.startswith(b"fpr:"))
        cls.public = vault_fixture.tool(cls.keys.secret, "--export", cls.primary)

    @classmethod
    def tearDownClass(cls):
        vault_fixture.VaultCli.doClassCleanups()

    def source(self, operation):
        isolated = tempfile.TemporaryDirectory(prefix="hb-fixture-")
        self.addCleanup(isolated.cleanup)
        whole = vault_fixture.tool(self.keys.secret, operation, self.primary)
        root = Path(isolated.name)
        env = {ENABLE: "1", PRIMARY: self.primary, RECIPIENT: self.keys.recipient,
               PUBLIC_EXPORT: b64(self.public), SECRET_EXPORT: b64(whole)}
        return env, (lambda: (root, lambda _: None))

    def test_actual_gnupg_offline_primary_and_single_decryption_subkey(self):
        env, stage = self.source("--export-secret-subkeys")
        root, homes, serving = prepare(env, stage=stage)
        self.addCleanup(cleanup, root, homes)
        self.assertEqual(serving[PUBLIC_HOME], str(root / "public"))
        self.assertEqual(serving[SECRET_HOME], str(root / "decrypt"))
        self.assertNotIn(SECRET_EXPORT, serving)
        self.assertNotIn(PUBLIC_EXPORT, serving)

    def test_actual_full_secret_export_is_refused(self):
        env, stage = self.source("--export-secret-keys")
        with self.assertRaises(BootstrapDenied):
            prepare(env, stage=stage)


if __name__ == "__main__":
    unittest.main(verbosity=2)
