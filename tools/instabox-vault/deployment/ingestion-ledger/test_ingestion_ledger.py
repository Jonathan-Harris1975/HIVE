"""Synthetic SQLite verification of fixed D1 statement; no provider calls."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
SCHEMA = (HERE / "0001_ingestion_claims.sql").read_text()
QUERY = (HERE / "claim_ingestion.sql").read_text()


class LedgerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "synthetic.sqlite"
        with sqlite3.connect(self.path) as db:
            db.executescript(SCHEMA)
        start = int(time.time()) - 1
        self.meta = ("a" * 32, "b" * 32, "c" * 64, 181, start, start + 90)

    def claim(self, values):
        with sqlite3.connect(self.path) as db:
            return db.execute(QUERY, values).fetchall()

    def test_durable_claim_exact_expected_provenance_and_repeat(self):
        first, = self.claim(self.meta)
        self.assertEqual(first[:2], self.meta[:2])
        self.assertEqual(first[3:], self.meta[2:4])
        self.assertEqual(self.claim((*self.meta[:2], "d" * 64, *self.meta[3:])), [])

    def test_database_clock_blocks_future_old_and_long_across_connections(self):
        now = int(time.time())
        for issued, expiry in [(now + 1, now + 91), (now - 91, now - 1), (now, now + 91)]:
            self.assertEqual(self.claim((*self.meta[:4], issued, expiry)), [])

    def test_concurrency_has_one_winner_and_update_delete_fail(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(len(x) for x in pool.map(self.claim, [self.meta] * 7)), 1)
        with sqlite3.connect(self.path) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE hive_vault_ingestion_claims SET ciphertext_bytes=351")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("DELETE FROM hive_vault_ingestion_claims")
        self.assertEqual(self.claim(self.meta), [])

    def test_size_over_gnuPG_service_envelope_denied(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.claim((*self.meta[:3], 9437185, *self.meta[4:]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
