"""In-memory HTTP fixtures for the separate ingestion claim client."""

from email.message import Message
import io
import unittest

from ingestion_claims import IngestionClaims, ClaimUnavailable, json_bytes

HOST = "hive-vault-ingestion-claims.example.invalid"
INSTANCE = "a" * 32
JOB = "b" * 32
DIGEST = "d" * 64
SIZE = 125


class Answer:
    def __init__(self, status=201, body=None, extra=None):
        self.status = status
        self.raw = body if body is not None else json_bytes({"instance": INSTANCE, "job_id": JOB, "claimed_at": 102,
                                                                              "sha256": DIGEST, "size_bytes": SIZE})
        self.body = io.BytesIO(self.raw)
        self.headers = Message()
        self.headers["Content-Type"] = "application/json"
        self.headers["Content-Length"] = str(len(self.raw))
        for name, value in extra or []:
            self.headers[name] = value

    def read(self, size):
        return self.body.read(size)

    def getheader(self, name):
        return self.headers.get(name)


class Fake:
    def __init__(self, answer):
        self.answer = answer
        self.calls = []
        self.closed = False

    def connect(self, host, port, timeout):
        assert host == HOST and port == 443 and timeout == 8
        return self

    def request(self, *args):
        self.calls.append(args)

    def getresponse(self):
        return self.answer

    def close(self):
        self.closed = True


class ClientTest(unittest.TestCase):
    def claim(self, answer, secret="e" * 64):
        self.fake = Fake(answer)
        client = IngestionClaims(host=HOST, token="X" * 43, access_id="c" * 32 + ".access",
                                 access_secret=secret, connect=self.fake.connect)
        return client.claim(INSTANCE, JOB, 101, DIGEST, SIZE)

    def test_matching_canonical_receipt_only(self):
        self.assertTrue(self.claim(Answer()))
        self.assertTrue(self.fake.closed)
        method, path, raw, h = self.fake.calls[0]
        self.assertEqual((method, path), ("POST", "/v1/ingestion-claims"))
        self.assertEqual(raw, json_bytes({"job_id": JOB, "instance": INSTANCE,
                                          "issued_at": 101, "expires_at": 191,
                                          "sha256": DIGEST, "size_bytes": SIZE}))
        self.assertIn("CF-Access-Client-Id", h)
        self.assertIn("Authorization", h)

    def test_current_opaque_access_secret_is_preserved_exactly(self):
        secret = "aB_9-z" * 9
        self.assertTrue(self.claim(Answer(), secret))
        self.assertEqual(self.fake.calls[0][3]["CF-Access-Client-Secret"], secret)

    def test_malformed_access_secret_fails_before_connection(self):
        for secret in ("A" * 53, "A" * 55, "G" * 64, "a" * 53 + " ",
                       "a" * 53 + "\n", "a" * 53 + ":", "a" * 53 + "/"):
            with self.subTest(length=len(secret)):
                with self.assertRaises(ClaimUnavailable):
                    self.claim(Answer(), secret)
                self.assertEqual(self.fake.calls, [])

    def test_denial_redirect_or_malformed_receipt_never_retried(self):
        cases = [Answer(409), Answer(302), Answer(503),
                 Answer(body=b'{"wrong":1}'),
                 Answer(body=json_bytes({"job_id": "e" * 32, "instance": INSTANCE, "claimed_at": 102,
                                         "sha256": DIGEST, "size_bytes": SIZE})),
                 Answer(body=json_bytes({"job_id": JOB, "instance": INSTANCE, "claimed_at": 191,
                                         "sha256": DIGEST, "size_bytes": SIZE})),
                 Answer(extra=[("Content-Length", "22")]), Answer(extra=[("Content-Encoding", "gzip")])]
        for answer in cases:
            with self.subTest(status=answer.status, data=answer.raw[:15]):
                with self.assertRaises(ClaimUnavailable):
                    self.claim(answer)
                self.assertTrue(self.fake.closed)
                self.assertEqual(len(self.fake.calls), 1)

    def test_never_accepts_arbitrary_broker_host(self):
        with self.assertRaises(ClaimUnavailable):
            IngestionClaims(host="example.invalid", token="X" * 43, access_id="c" * 32 + ".access",
                            access_secret="e" * 64)


if __name__ == "__main__":
    unittest.main(verbosity=2)
