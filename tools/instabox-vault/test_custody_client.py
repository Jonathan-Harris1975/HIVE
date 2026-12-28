import hashlib
import json
from email.message import Message
import io
import unittest

from http.client import HTTPSConnection
from custody_client import BINARY, HOST, SAGE_HOST, SAGE_ENABLE, SAGE_TOKEN, Custody, CustodyUnavailable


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
        self.expected_host = HOST
        self.expected_port = 8000

    def connect(self, host, port, timeout):
        assert host == self.expected_host and port == self.expected_port and timeout == 200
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
        data = data if self.replacement is None else self.replacement
        stream = io.BufferedReader(io.BytesIO(data))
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

    def test_sage_opt_in_pinned_verified_tls_and_roles(self):
        self.f.expected_host, self.f.expected_port = SAGE_HOST, 443
        cfg = Custody.from_env({SAGE_ENABLE: "1", SAGE_TOKEN: "s" * 43}, "a" * 43)
        self.assertIs(cfg._connection, HTTPSConnection)
        conn = cfg._connection(SAGE_HOST, 443)
        self.assertTrue(conn._context.check_hostname)
        conn.close()
        c = Custody(SAGE_HOST, "a" * 43, sage_token="s" * 43, connection=self.f.connect)
        self.assertEqual(c.put(self.f.receipt, self.f.blob)["status"], "stored")
        self.assertEqual(c.restore(self.f.receipt), self.f.blob)
        path = "/v1/egress/hive-vault/custody/objects/" + "b" * 32
        for method, actual, body, headers in self.f.calls:
            self.assertEqual(headers["Authorization"], "Bearer " + "s" * 43)
            self.assertEqual(headers["X-Sage-Upstream-Authorization"], "Bearer " + "a" * 43)
            if method == "PUT":
                self.assertEqual((actual, body), (path, self.f.blob))
                self.assertEqual(headers["Content-Type"], BINARY)
            else:
                self.assertEqual((actual, body), (path + "/restore", None))
                self.assertEqual(headers["Content-Length"], "0")
                self.assertNotIn("Content-Type", headers)
        self.assertEqual(Custody.from_env({SAGE_TOKEN: "s" * 43}, "a" * 43)._host, HOST)

    def test_invalid_modes_reused_tokens_and_host_overrides_are_rejected(self):
        for env in ({SAGE_ENABLE: "1"}, {SAGE_ENABLE: "true"},
                    {SAGE_ENABLE: "1", SAGE_TOKEN: "a" * 43},
                    {SAGE_ENABLE: "1", SAGE_TOKEN: "x" * 42},
                    {SAGE_ENABLE: "1", SAGE_TOKEN: "s" * 43,
                     "HIVE_VAULT_OTHER_ACCESS_SECRET": "s" * 43}):
            with self.subTest(env=env), self.assertRaises(CustodyUnavailable):
                Custody.from_env(env, "a" * 43)
        with self.assertRaises(CustodyUnavailable):
            Custody.from_env({SAGE_ENABLE: "1", SAGE_TOKEN: "s" * 43}, "a" * 43,
                             distinct=("s" * 43,))
        for host in (SAGE_HOST + ".", "https://" + SAGE_HOST, SAGE_HOST + ":443"):
            with self.assertRaises(CustodyUnavailable):
                Custody(host, "a" * 43, sage_token="s" * 43)
        self.assertFalse(self.f.calls)

    def test_sage_failure_has_no_native_fallback(self):
        self.f.expected_host, self.f.expected_port = SAGE_HOST, 443
        c = Custody(SAGE_HOST, "a" * 43, sage_token="s" * 43, connection=self.f.connect)
        self.f.status = 503
        with self.assertRaises(CustodyUnavailable):
            c.restore(self.f.receipt)
        self.assertEqual(len(self.f.calls), 1)
        self.assertEqual(self.f.closed, 1)

    def test_duplicate_receipt_and_download_header_are_denied(self):
        self.f.replacement = json.dumps({**self.f.receipt, "status": "stored"}).encode()[:-1] + b', "status":"stored"}'
        with self.assertRaises(CustodyUnavailable):
            self.c.put(self.f.receipt, self.f.blob)
        self.f.replacement = None
        self.f.extra = [("Content-Disposition", "attachment")]
        with self.assertRaises(CustodyUnavailable):
            self.c.restore(self.f.receipt)


if __name__ == "__main__":
    unittest.main()
