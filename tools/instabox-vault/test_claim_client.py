from email.message import Message
import json
from unittest import TestCase, main
from unittest.mock import patch

from claim_client import ClaimDenied, claim_verified, encode

HOST = "vault-claims.example.invalid"
ENV = {
    "HIVE_VAULT_EXPORT_CLAIMS_ENABLED": "1",
    "HIVE_VAULT_ROLE": "export",
    "HIVE_VAULT_INSTANCE": "a" * 32,
    "HIVE_VAULT_EXPORT_CLAIM_HOST": HOST,
    "HIVE_VAULT_EXPORT_CALLER_TOKEN": "Z" * 43,
    "HIVE_VAULT_EXPORT_ACCESS_CLIENT_ID": "fixture-service-token.access",
    "HIVE_VAULT_EXPORT_ACCESS_CLIENT_SECRET": "fixture-service-secret-no-production-value",
}
PERMIT = {
    "version": 1, "action": "export-ciphertext", "instance": "a" * 32, "grant": "b" * 32,
    "object_id": "c" * 32, "sha256": "d" * 64, "size_bytes": 315, "issued_at": 900, "expires_at": 990,
}
META = {k: v for k, v in PERMIT.items() if k not in {"version", "action"}}
RESULT = {**{k: v for k, v in META.items() if not k.endswith("_at")}, "claimed_at": 915}


class ReceiptClient(TestCase):
    def test_projects_metadata_only_and_returns_exact_receipt(self):
        def exchange(host, headers, raw):
            self.assertEqual(host, HOST)
            self.assertEqual(headers["Authorization"], "Bearer " + ENV["HIVE_VAULT_EXPORT_CALLER_TOKEN"])
            self.assertEqual(headers["CF-Access-Client-Id"], ENV["HIVE_VAULT_EXPORT_ACCESS_CLIENT_ID"])
            self.assertEqual(raw, encode(META))
            self.assertEqual(json.loads(raw), META)
            return encode(RESULT)
        self.assertEqual(claim_verified(PERMIT, env=ENV, exchange=exchange), RESULT)

    def test_disabled_distinct_roles_no_network(self):
        def no_exchange(*_):
            self.fail("made unauthorised request")
        for change in (
            {"HIVE_VAULT_EXPORT_CLAIMS_ENABLED": "0"},
            {"HIVE_VAULT_ROLE": "seal"},
            {"HIVE_VAULT_ROLE": "transport"},
            {"HIVE_VAULT_EXPORT_CLAIM_HOST": "foo.workers.dev"},
            {"HIVE_VAULT_EXPORT_CLAIM_HOST": "foo.pages.dev"},
            {"HIVE_VAULT_EXPORT_CLAIM_HOST": "vault-claims.example.invalid:8443"},
            {"HIVE_VAULT_EXPORT_ACCESS_CLIENT_SECRET": ""},
        ):
            with self.assertRaises(ClaimDenied):
                claim_verified(PERMIT, env={**ENV, **change}, exchange=no_exchange)

    def test_invalid_or_unscoped_permits_no_network(self):
        def no_exchange(*_):
            self.fail("made unauthorised request")
        for change in (
            {"version": True}, {"action": "export-plaintext"}, {"object_id": "not-known"},
            {"instance": "e" * 32}, {"size_bytes": True}, {"size_bytes": 34603009},
            {"expires_at": 850}, {"expires_at": 1600}, {"signature": "must not travel"},
        ):
            with self.assertRaises(ClaimDenied):
                claim_verified({**PERMIT, **change}, env=ENV, exchange=no_exchange)

    def test_wrong_and_ambiguous_receipts_denied_without_second_attempt(self):
        for returned in (
            encode({**RESULT, "claimed_at": PERMIT["expires_at"]}),
            encode({**RESULT, "claimed_at": True}),
            encode({**RESULT, "object_id": "e" * 32}),
            encode({**RESULT, "size_bytes": 316}),
            encode({**RESULT, "grant": "e" * 32}),
            encode({**RESULT, "instance": "e" * 32}),
            encode({**RESULT, "allow": True}),
            b"",
            b"X" * 2048,
            b" " + encode(RESULT),
            encode(RESULT).replace(b'"size_bytes":', b'"size_bytes":315,"size_bytes":'),
        ):
            count = []
            def exchange(*_):
                count.append(1)
                return returned
            with self.assertRaises(ClaimDenied):
                claim_verified(PERMIT, env=ENV, exchange=exchange)
            self.assertEqual(count, [1])

    def test_timeout_denial_does_not_leak_or_retry(self):
        count = []
        def exchange(*_):
            count.append(1)
            raise TimeoutError("opaque-sensitive-token")
        with self.assertRaises(ClaimDenied) as raised:
            claim_verified(PERMIT, env=ENV, exchange=exchange)
        self.assertEqual(count, [1])
        self.assertNotIn("opaque-sensitive-token", str(raised.exception))

    def test_actual_https_exchange_shape_pinned_and_never_redirected(self):
        raw = encode(RESULT)
        test = self
        calls = []
        http_status, response_raw = [201], [raw]

        class Stream:
            def settimeout(self, n):
                test.assertGreater(n, 0)

        class Response:
            def __init__(self):
                self.status = http_status[0]
                self.raw = response_raw[0]
                self.headers = Message()
                self.headers["Content-Type"] = "application/json"
                self.headers["Content-Length"] = str(len(raw))
                self.headers["Cache-Control"] = "no-store"
            def read1(self, n):
                received, self.raw = self.raw[:min(n, 15)], self.raw[min(n, 15):]
                return received
            def close(self):
                pass

        class Connection:
            def __init__(self, host, port, *, timeout, context):
                test.assertEqual((host, port), (HOST, 443))
                test.assertTrue(context.check_hostname)
                self.sock = Stream()
            def connect(self):
                pass
            def request(self, method, path, *, body, headers):
                calls.append((method, path))
                test.assertEqual(body, encode(META))
                test.assertEqual(headers["Content-Length"], str(len(body)))
            def getresponse(self):
                return Response()
            def close(self):
                pass

        with patch("claim_client.http.client.HTTPSConnection", Connection):
            self.assertEqual(claim_verified(PERMIT, env=ENV), RESULT)
            for status in (302, 409, 503):
                http_status[0] = status
                with self.assertRaises(ClaimDenied):
                    claim_verified(PERMIT, env=ENV)
            http_status[0] = 201
            response_raw[0] = b""
            with self.assertRaises(ClaimDenied):
                claim_verified(PERMIT, env=ENV)
        self.assertEqual(calls, [("POST", "/v1/export-claims")] * 5)


if __name__ == "__main__":
    main(verbosity=2)
