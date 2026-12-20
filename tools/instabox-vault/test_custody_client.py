import hashlib
import json
from email.message import Message
import io
import unittest

from custody_client import BINARY, HOST, Custody, CustodyUnavailable


class Fixture:
    def __init__(self):
        self.calls = []
        self.blob = b"\x85fixture-ciphertext"
        self.receipt = {"object_id": "b" * 32, "sha256": hashlib.sha256(self.blob).hexdigest(),
                        "size_bytes": len(self.blob)}
        self.closed = 0
        self.status = 200
        self.extra = []
        self.replacement = None

    def connect(self, host, port, timeout):
        assert host == HOST and port == 8000 and timeout == 200
        return self

    def request(self, method, path, body, headers):
        self.calls.append((method, path, body, headers))

    def getresponse(self):
        method, _, _, _ = self.calls[-1]
        if method == "PUT":
            data = json.dumps({**self.receipt, "status": "stored"}).encode()
            content_type = "application/json"
        else:
            data = self.blob
            content_type = BINARY
        stream = io.BufferedReader(io.BytesIO(data if self.replacement is None else self.replacement))
        stream.status = self.status
        stream.headers = Message()
        stream.headers["Content-Length"] = str(len(data))
        stream.headers["Content-Type"] = content_type
        if method == "POST":
            stream.headers["X-Vault-SHA256"] = self.receipt["sha256"]
        for k, v in self.extra:
            stream.headers[k] = v
        stream.getheader = stream.headers.get
        return stream

    def close(self):
        self.closed += 1


class TestCustody(unittest.TestCase):
    def setUp(self):
        self.f = Fixture()
        self.c = Custody(HOST, "a" * 43, connection=self.f.connect)

    def test_store_and_internal_restore(self):
        self.assertEqual(self.c.put(self.f.receipt, self.f.blob)["status"], "stored")
        self.assertEqual(self.c.restore(self.f.receipt), self.f.blob)
        self.assertEqual(self.f.calls[0][1], "/v1/objects/" + "b" * 32)
        self.assertEqual(self.f.calls[1][1], "/v1/objects/" + "b" * 32 + "/restore")
        self.assertEqual(self.f.calls[0][3]["Authorization"], "Bearer " + "a" * 43)
        self.assertEqual(self.f.closed, 2)

    def test_pin_requires_the_fully_qualified_private_mesh_name(self):
        self.assertEqual(HOST, "hive-vault-transport.hive-vault.internal")
        for host in ("hive-vault-transport.hive-vault", HOST + ".", "hive-vault-transport"):
            with self.subTest(host=host), self.assertRaises(CustodyUnavailable):
                Custody(host, "a" * 43, connection=self.f.connect)
        self.assertFalse(self.f.calls)

    def test_redirect_is_denied_without_second_request(self):
        self.f.status = 302
        self.f.extra.append(("Location", "https://example.com/"))
        with self.assertRaises(CustodyUnavailable):
            self.c.restore(self.f.receipt)
        self.assertEqual(len(self.f.calls), 1)

    def test_digest_mismatch_denied_in_both_directions(self):
        altered = self.f.blob[:-1] + b"x"
        with self.assertRaises(CustodyUnavailable):
            self.c.put(self.f.receipt, altered)
        self.assertFalse(self.f.calls)
        self.f.replacement = altered
        with self.assertRaises(CustodyUnavailable):
            self.c.restore(self.f.receipt)

    def test_invalid_size_route_and_environment(self):
        for field, value in (("object_id", "../x"), ("size_bytes", True), ("sha256", "ab")):
            with self.assertRaises(CustodyUnavailable):
                self.c.restore({**self.f.receipt, field: value})
        with self.assertRaises(CustodyUnavailable):
            Custody("outside.example.com", "a" * 43)
        self.assertFalse(self.f.calls)

    def test_ambiguous_headers_denied(self):
        self.f.extra.append(("Content-Length", str(len(self.f.blob))))
        with self.assertRaises(CustodyUnavailable):
            self.c.restore(self.f.receipt)


if __name__ == "__main__":
    unittest.main()
