"""Local SQLite acceptance of the intended D1 claims contract; no live D1 access."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
MIGRATE = (HERE / "claim-ledger/0001_export_claims.sql").read_text()
CLAIM = (HERE / "claim-ledger/claim_export.sql").read_text()


class ClaimsTest(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.path = Path(private.name) / "synthetic.db"
        with sqlite3.connect(self.path) as conn:
            conn.executescript(MIGRATE)
        now = int(time.time())
        self.permit = ("a" * 32, "b" * 32, "c" * 32, "d" * 64, 315, now - 1, now + 598)

    def claim(self, values=None):
        with sqlite3.connect(self.path, timeout=10) as conn:
            result = conn.execute(CLAIM, self.permit if values is None else values).fetchall()
        return result

    def test_first_claim_persists_across_process_restart_and_rejects_identical_retry(self):
        row, = self.claim()
        self.assertEqual(row[:5], self.permit[:5])
        self.assertEqual(self.claim(), [])
        self.assertEqual(self.claim((*self.permit[:2], "e" * 32, *self.permit[3:])), [])

    def test_concurrent_connections_one_winner(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.claim(), range(9)))
        self.assertEqual(sum(len(res) for res in results), 1)

    def test_database_clock_rejects_expired_future_and_excess_window(self):
        now = int(time.time())
        for issued, expires in ((now - 30, now - 1), (now + 30, now + 42), (now - 1, now + 600)):
            self.assertEqual(self.claim((*self.permit[:5], issued, expires)), [])
        self.assertEqual(len(self.claim()), 1)

    def test_bad_metadata_cannot_create_a_claim(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.claim((*self.permit[:3], "checksum-no", *self.permit[4:]))
        with self.assertRaises(sqlite3.IntegrityError):
            self.claim((*self.permit[:4], 34603009, *self.permit[5:]))
        self.assertEqual(len(self.claim()), 1)

    def test_insert_or_replace_cannot_rewrite_prior_receipt(self):
        prior, = self.claim()
        with sqlite3.connect(self.path) as conn:
            conn.execute("PRAGMA recursive_triggers = OFF")
            conn.execute("INSERT OR REPLACE INTO hive_vault_export_claims VALUES (?,?,?,?,?,?,?,?)",
                         (*self.permit[:4], 700, *self.permit[5:], prior[-1]))
            actual, = conn.execute("SELECT ciphertext_bytes FROM hive_vault_export_claims").fetchall()
        self.assertEqual(actual[0], self.permit[4])

    def test_safety_triggers_reject_edit_and_delete(self):
        self.claim()
        with sqlite3.connect(self.path) as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE hive_vault_export_claims SET ciphertext_bytes=37")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM hive_vault_export_claims")
        self.assertEqual(self.claim(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
