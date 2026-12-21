"""Synthetic outbound contract; no network listener or provider credentials."""

import asyncio
import base64
from contextlib import contextmanager
import hashlib
from http.client import HTTPMessage
import os
import socket
import ssl
import struct
import threading
import time
import unittest
from unittest.mock import patch

from browser_approval import ApprovalWindow
from ingestion_claims import json_bytes
import owner_outbound as outbound
from owner_delivery import PrivateOwnerDelivery, ROUTE, settings
from owner_delivery_evidence import EvidenceDenied
from private_app import PrivateApp
import test_owner_delivery as existing

INST = "a" * 32
BLOB = b"synthetic GPG ciphertext fixture"
WALL = 1_000
CONFIG = outbound.RelayConfig(INST, "1" * 32 + ".access", "2" * 64, "x" * 43)


def message(now=WALL, **adjust):
    return json_bytes({"instance": INST, "delivery_id": existing.DELIVERY, "epoch": "b" * 32,
                       "ticket": "c" * 64, "expires_at": now + 10} | adjust).decode("ascii")


class FakeControl:
    def __init__(self, data):
        self.data = data
        self.connected = True
        self.open = 0

    def live(self):
        return self.connected

    def read(self, timeout):
        assert timeout == 1
        return self.data

    @contextmanager
    def __call__(self, _, *, cancel):
        self.open += 1
        try:
            yield self
        finally:
            self.connected = False


class Ack:
    def __init__(self, status=200, **extra):
        self.status = status
        self.headers = HTTPMessage()
        for key, val in {"Content-Type": "application/json", "Content-Length": str(len(outbound.ACK)),
                         "Cache-Control": "no-store"}.items():
            self.headers.add_header(key, val)
        for key, val in extra.items():
            self.headers.add_header(key.replace("_", "-"), val)
        self.reads = 0

    def read(self, size):
        assert size == len(outbound.ACK) + 1
        self.reads += 1
        return outbound.ACK

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class FakeHTTPS:
    def __init__(self, ack=None):
        self.ack = ack or Ack()
        self.sent = []
        self.sock = self
        self.disconnect_on_connect = None

    def connect(self):
        if self.disconnect_on_connect:
            self.disconnect_on_connect()

    def settimeout(self, seconds):
        assert 0 < seconds <= 4

    def shutdown(self, direction):
        assert direction == socket.SHUT_RDWR

    def request(self, method, path, *, body, headers):
        self.sent.append((method, path, body, dict(headers)))

    def getresponse(self):
        return self.ack

    def close(self):
        pass


class OutboundTest(unittest.TestCase):
    def test_bounded_single_ticket_canonical_text_only(self):
        good = outbound.parse_frame(message(), INST, WALL)
        self.assertEqual(good.delivery_id, existing.DELIVERY)
        for wrong in (message().encode(), " " + message(), message(ticket="c" * 32),
                      message(instance="d" * 32), message(expires_at=True), message(expires_at=WALL),
                      message(expires_at=WALL + 26), message(path="/evil"), "x" * 513,
                      message().replace('"epoch":', '"epoch":"a","epoch":', 1)):
            with self.subTest(wrong_type=type(wrong).__name__), self.assertRaises(outbound.RelayDenied):
                outbound.parse_frame(wrong, INST, WALL)

    def test_real_existing_signed_provenance_readback_claim_then_single_post(self):
        existing.RuntimeTest.setUpClass()
        self.addCleanup(existing.RuntimeTest.tearDownClass)
        f = existing.RuntimeTest("test_actual_entrypoint_emits_only_verified_ciphertext")
        f.setUp()
        self.addCleanup(f.doCleanups)
        calls = []
        control = FakeControl(message(f.fixture.read_at))

        def upload(_, work, data, guard, deadline):
            self.assertTrue(guard())
            self.assertGreater(deadline, time.monotonic())
            self.assertEqual(f.trace, ["evidence", "verified_provenance", "restore", "consume_export_grant"])
            self.assertTrue(f.fixture.used)
            calls.append((work.delivery_id, data))

        worker = outbound.Runtime(CONFIG, f.release.process, control=control, upload=upload, clock=lambda: f.fixture.read_at)
        self.assertTrue(worker.one())
        self.assertEqual(calls, [(existing.DELIVERY, f.fixture.cipher)])
        self.assertFalse(control.connected)
        control.connected = True
        with self.assertRaises(outbound.RelayDenied):
            worker.one()  # local duplicate denied before recontacting evidence
        self.assertEqual(len(f.trace), 4)
        restarted = outbound.Runtime(CONFIG, f.release.process, control=FakeControl(message(f.fixture.read_at)),
                                     upload=upload, clock=lambda: f.fixture.read_at)
        with self.assertRaises(EvidenceDenied):
            restarted.one()  # durable fixture independent of this worker
        self.assertEqual(len(calls), 1)

    def test_suppress_bytes_on_stale_permit_control_disconnect_or_stop(self):
        for kind in ("stale", "disconnect", "stop", "oversize"):
            with self.subTest(kind=kind):
                control = FakeControl(message())
                def release(_):
                    if kind == "disconnect":
                        control.connected = False
                    if kind == "stop":
                        worker.stop()
                    return (b"x" * (outbound.MAX_CIPHERTEXT + 1) if kind == "oversize" else BLOB,
                            ApprovalWindow(1, WALL if kind == "stale" else WALL+10))
                worker = outbound.Runtime(CONFIG, release, control=control,
                                          upload=lambda *_: self.fail("no POST allowed"), clock=lambda: WALL)
                with self.assertRaises(outbound.RelayDenied):
                    worker.one()

    def test_post_exact_host_headers_hash_and_ack_no_payload_replay(self):
        work = outbound.parse_frame(message(), INST, WALL)
        conn = FakeHTTPS()
        with patch("owner_outbound.http.client.HTTPSConnection", return_value=conn) as make:
            outbound.post_bytes(CONFIG, work, BLOB, lambda: True, time.monotonic()+3)
        self.assertEqual(make.call_args.args, (outbound.HOST, 443))
        method, path, sent, headers = conn.sent[0]
        self.assertEqual((method,path,sent), ("POST","/v1/runtime-ciphertext",BLOB))
        self.assertEqual(headers["Content-Length"], str(len(BLOB)))
        self.assertEqual(headers["X-Vault-Sha256"], hashlib.sha256(BLOB).hexdigest())
        self.assertEqual(headers["X-Vault-Release-State"], "claim-consumed")
        self.assertNotIn("Origin",headers)
        self.assertNotIn("Cookie",headers)
        self.assertEqual(conn.ack.reads, 1)

    def test_invalid_http_status_or_headers_denied_without_retry_or_body_read(self):
        work = outbound.parse_frame(message(), INST, WALL)
        for ack in (Ack(302,Location="https://unapproved.invalid/"), Ack(204),
                    Ack(Content_Length="50000"),Ack(Content_Encoding="gzip"),Ack(Transfer_Encoding="chunked")):
            with self.subTest(status=ack.status,headers=list(ack.headers)):
                conn = FakeHTTPS(ack)
                with patch("owner_outbound.http.client.HTTPSConnection", return_value=conn):
                    with self.assertRaises(outbound.RelayDenied):
                        outbound.post_bytes(CONFIG,work,BLOB,lambda:True,time.monotonic()+3)
                self.assertEqual(len(conn.sent),1)
                self.assertEqual(ack.reads,0)

    def test_abort_after_tls_connect_sends_no_http_body(self):
        work = outbound.parse_frame(message(), INST, WALL)
        conn = FakeHTTPS()
        disconnected = threading.Event()
        conn.disconnect_on_connect = disconnected.set
        with patch("owner_outbound.http.client.HTTPSConnection", return_value=conn):
            with self.assertRaises(outbound.RelayDenied):
                outbound.post_bytes(CONFIG,work,BLOB,lambda:not disconnected.is_set(),time.monotonic()+3)
        self.assertEqual(conn.sent,[])

    def test_unsafe_ca_keylogging_environment_not_used(self):
        with patch.dict(os.environ,{"SSLKEYLOGFILE":"/run/should-not-be-written"}):
            ctx = outbound.tls_context()
        self.assertTrue(ctx.check_hostname)
        self.assertEqual(ctx.verify_mode,ssl.CERT_REQUIRED)
        self.assertEqual(ctx.minimum_version,ssl.TLSVersion.TLSv1_3)
        self.assertIsNone(ctx.keylog_filename)

    def test_library_direct_handshake_rejects_redirect_with_no_second_socket(self):
        client,server = socket.socketpair()
        seen = []

        def reply_once():
            server.settimeout(3)
            try:
                request = b""
                while b"\r\n\r\n" not in request:
                    segment = server.recv(2048)
                    if not segment:
                        return
                    request += segment
                seen.append(request)
                server.sendall(b"HTTP/1.1 302 Found\r\nLocation: wss://unapproved.invalid/stolen\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            finally:
                server.close()

        thread = threading.Thread(target=reply_once)
        thread.start()
        from websockets.exceptions import InvalidStatus
        with patch("owner_outbound.direct_control_socket", return_value=client) as make:
            with self.assertRaises(InvalidStatus):
                with outbound.control_link(CONFIG):
                    self.fail("redirect cannot yield a valid channel")
        thread.join(timeout=4)
        self.assertEqual(make.call_count,1)
        self.assertEqual(len(seen),1)
        self.assertIn(b"GET /v1/runtime-control HTTP/1.1",seen[0])
        self.assertNotIn(b"\r\nOrigin:",seen[0])
        self.assertNotIn(b"\r\nCookie:",seen[0])
        self.assertNotIn(b"permessage-deflate",seen[0])

    def test_library_reads_one_valid_server_text_frame_and_keeps_binary_out(self):
        client,server = socket.socketpair()
        fixture_frame = message().encode("ascii")
        server_closed = threading.Event()

        def respond():
            server.settimeout(4)
            try:
                doc=b""
                while b"\r\n\r\n" not in doc:
                    s=server.recv(1024)
                    if not s:
                        return
                    doc+=s
                key=next(x.split(b":",1)[1].strip() for x in doc.split(b"\r\n") if x.lower().startswith(b"sec-websocket-key:"))
                std=b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
                accept=base64.b64encode(hashlib.sha1(key+std,usedforsecurity=False).digest())
                server.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: "+accept+b"\r\n\r\n")
                server.sendall(b"\x81\x7e"+struct.pack("!H",len(fixture_frame))+fixture_frame)
                server.recv(1024)
                server.sendall(b"\x88\x02\x03\xe8")
            finally:
                server.close()
                server_closed.set()

        t=threading.Thread(target=respond)
        t.start()
        with patch("owner_outbound.direct_control_socket",return_value=client):
            with outbound.control_link(CONFIG) as path:
                self.assertTrue(path.live())
                self.assertEqual(path.read(2),fixture_frame.decode())
        t.join(timeout=4)
        self.assertTrue(server_closed.is_set())

    def test_outbound_must_be_exact_explicit_unique_and_mutually_exclusive(self):
        env = {
            "HIVE_VAULT_OUTBOUND_OWNER_DELIVERY_ENABLED": "1", "HIVE_VAULT_EXPORT_CLAIMS_ENABLED": "1",
            outbound.RELAY_HOST: outbound.HOST, outbound.RELAY_ACCESS_ID: "4" * 32 + ".access",
            outbound.RELAY_ACCESS_SECRET: "4" * 64, outbound.OUTBOUND_CLIENT: "R" * 43,
            "HIVE_VAULT_INSTANCE": INST, "HIVE_VAULT_OWNER_ACTOR": "12345",
            "HIVE_VAULT_BROWSER_APPROVAL_ISSUER": "owner-issuer-fixture",
            "HIVE_VAULT_BROWSER_APPROVAL_AUDIENCE": "vault-audience-fixture",
            "HIVE_VAULT_BROWSER_APPROVAL_ORIGIN": "https://owner.example.invalid",
            "HIVE_VAULT_BROWSER_APPROVAL_KID": "fixture-key", "HIVE_VAULT_BROWSER_APPROVAL_PUBLIC_KEY": "e" * 64,
            "HIVE_VAULT_OWNER_DELIVERY_CALLER_TOKEN": "A" * 43, "HIVE_VAULT_TRANSPORT_CALLER_TOKEN": "B" * 43,
            "HIVE_VAULT_EXPORT_CALLER_TOKEN": "C" * 43, "HIVE_VAULT_DELIVERY_EVIDENCE_TOKEN": "D" * 43,
            "HIVE_VAULT_VERIFIED_PROVENANCE_TOKEN": "E" * 43,
            "HIVE_VAULT_DELIVERY_EVIDENCE_HOST": "hive-vault-delivery-evidence.example.invalid",
            "HIVE_VAULT_DELIVERY_EVIDENCE_ACCESS_ID": "1" * 32 + ".access",
            "HIVE_VAULT_DELIVERY_EVIDENCE_ACCESS_SECRET": "1" * 64,
            "HIVE_VAULT_VERIFIED_PROVENANCE_HOST": "hive-vault-provenance.example.invalid",
            "HIVE_VAULT_VERIFIED_PROVENANCE_ACCESS_ID": "2" * 32 + ".access",
            "HIVE_VAULT_VERIFIED_PROVENANCE_ACCESS_SECRET": "2" * 64,
            "HIVE_VAULT_EXPORT_CLAIM_HOST": "hive-vault-export-claim.example.invalid",
            "HIVE_VAULT_EXPORT_ACCESS_CLIENT_ID": "3" * 32 + ".access",
            "HIVE_VAULT_EXPORT_ACCESS_CLIENT_SECRET": "3" * 64,
        }
        with patch("owner_delivery.os.geteuid", return_value=10001):
            self.assertIsInstance(outbound.configured(env),outbound.Runtime)
            self.assertIsNone(settings(env))  # does not open the Koyeb inbound route

            # Exercise the real Koyeb bootstrap's pre-exec environment
            # projection, not an unfiltered in-process environment.
            from pathlib import Path
            import crypto_bootstrap as bootstrap
            pub, sec = Path("/synthetic/public"), Path("/synthetic/decrypt")
            def project(values):
                return bootstrap.clean_env(values, pub, sec)

            projected = project(env | {bootstrap.SECRET_EXPORT: "fixture-not-for-serving",
                                       "INSTABOX_API_KEY": "fixture-transport-only"})
            self.assertIsInstance(outbound.configured(projected), outbound.Runtime)
            self.assertIsNone(settings(projected))
            for name in (bootstrap.SECRET_EXPORT, "INSTABOX_API_KEY",
                         "HIVE_VAULT_OWNER_DELIVERY_CALLER_TOKEN"):
                self.assertNotIn(name, projected)
            inbound = project(env | {bootstrap.OWNER_OUTBOUND: "0", bootstrap.OWNER_INBOUND: "1"})
            self.assertIsNotNone(settings(inbound))
            self.assertIsNone(outbound.configured(inbound))
            for name in (outbound.RELAY_HOST, outbound.RELAY_ACCESS_ID,
                         outbound.RELAY_ACCESS_SECRET, outbound.OUTBOUND_CLIENT):
                self.assertNotIn(name, inbound)
            off = project(env | {bootstrap.OWNER_OUTBOUND: "0"})
            self.assertIsNone(outbound.configured(off))
            self.assertIsNone(settings(off))
            self.assertNotIn(outbound.RELAY_ACCESS_SECRET, off)
            with self.assertRaises(bootstrap.BootstrapDenied):
                project(env | {bootstrap.OWNER_INBOUND: "1"})
            with self.assertRaises(bootstrap.BootstrapDenied):
                project(env | {bootstrap.OWNER_OUTBOUND: "yes"})

            for changes in (
                {"HIVE_VAULT_PRIVATE_OWNER_DELIVERY_ENABLED":"1"},
                {"HIVE_VAULT_OUTBOUND_OWNER_DELIVERY_ENABLED":"0"},
                {"HIVE_VAULT_EXPORT_CLAIMS_ENABLED":"0"},
                {outbound.RELAY_HOST:outbound.HOST+".invalid"},
                {outbound.RELAY_ACCESS_SECRET:""},
                {outbound.RELAY_ACCESS_SECRET:"1"*64},
                {outbound.RELAY_ACCESS_ID:"1"*32+".access"},
                {outbound.OUTBOUND_CLIENT:"D"*43},
                {"HIVE_VAULT_INGESTION_CF_ACCESS_ID":"4"*32+".access"},
            ):
                with self.subTest(keys=list(changes)):
                    self.assertIsNone(outbound.configured(env|changes))
        with patch("owner_delivery.os.geteuid",return_value=0):
            self.assertIsNone(outbound.configured(env))

    def test_shutdown_during_dns_does_not_open_a_socket_after_join_times_out(self):
        started = threading.Event()
        unblock = threading.Event()

        def resolver(*_a, **_k):
            started.set()
            if not unblock.wait(5):
                raise AssertionError("DNS fixture was not released")
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.0.2.11", 443))]

        worker = outbound.Runtime(CONFIG, lambda *_: self.fail("no approval claim"))
        with patch("owner_outbound.socket.getaddrinfo", side_effect=resolver), \
                patch("owner_outbound.socket.socket") as s, patch("owner_outbound.tls_context") as tls:
            worker.start()
            try:
                self.assertTrue(started.wait(2))
                worker.stop()
                self.assertTrue(worker.thread.is_alive(), "simulates an uncancellable host DNS call")
            finally:
                unblock.set()
                worker.thread.join(timeout=2)
            self.assertFalse(worker.thread.is_alive())
            s.assert_not_called()
            tls.assert_not_called()

    def test_shutdown_closes_inflight_tcp_and_does_not_enter_tls(self):
        connected = threading.Event()
        aborted = threading.Event()

        class Raw:
            def __init__(self):
                self.closed = False

            def settimeout(self, _):
                pass

            def connect(self, _):
                connected.set()
                if not aborted.wait(2):
                    raise AssertionError("TCP fixture was not cancelled")
                # Simulates the kernel reporting a racing successful connect.

            def shutdown(self, _):
                aborted.set()

            def close(self):
                self.closed = True

        worker = outbound.Runtime(CONFIG, lambda *_: self.fail("no approval claim"))
        raw = Raw()
        address = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.0.2.12", 443))]
        with patch("owner_outbound.socket.getaddrinfo", return_value=address), \
                patch("owner_outbound.socket.socket", return_value=raw), \
                patch("owner_outbound.tls_context") as tls:
            worker.start()
            self.assertTrue(connected.wait(2))
            worker.stop()
            self.assertFalse(worker.thread.is_alive())
            self.assertTrue(raw.closed)
            tls.assert_not_called()

    def test_shutdown_closes_inflight_tls_and_does_not_enter_websocket(self):
        started = threading.Event()
        aborted = threading.Event()

        class FakeSocket:
            def __init__(self):
                self.closed = False

            def settimeout(self, _):
                pass

            def connect(self, _):
                pass

            def shutdown(self, _):
                aborted.set()

            def close(self):
                self.closed = True

        class FakeTLS(FakeSocket):
            def do_handshake(self):
                started.set()
                if not aborted.wait(2):
                    raise AssertionError("TLS fixture was not cancelled")

        worker = outbound.Runtime(CONFIG, lambda *_: self.fail("no approval claim"))
        raw, tls = FakeSocket(), FakeTLS()
        address = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.0.2.13", 443))]
        with patch("owner_outbound.socket.getaddrinfo", return_value=address), \
                patch("owner_outbound.socket.socket", return_value=raw), \
                patch("owner_outbound.tls_context") as context, \
                patch("websockets.sync.client.ClientConnection") as ws:
            context.return_value.wrap_socket.return_value = tls
            worker.start()
            self.assertTrue(started.wait(2))
            worker.stop()
            self.assertFalse(worker.thread.is_alive())
            self.assertTrue(raw.closed)
            self.assertTrue(tls.closed)
            ws.assert_not_called()
            self.assertFalse(context.return_value.wrap_socket.call_args.kwargs["do_handshake_on_connect"])

    def test_shutdown_between_socket_and_websocket_context_sends_no_auth_handshake(self):
        stop = outbound.ControlStop(threading.Event())
        client, server = socket.socketpair()
        self.addCleanup(server.close)
        stopped_at_context = threading.Event()

        class WS:
            def __init__(self, *_a, **_kw):
                # Stop while the already constructed TLS socket is about to
                # enter the library's credential-bearing handshake.
                stop.stop()
                stopped_at_context.set()

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def handshake(self, *_a, **_kw):
                raise AssertionError("an authenticated handshake must not start")

        def prepared(cancel):
            cancel.attach(client)
            return client

        with patch("owner_outbound.direct_control_socket", side_effect=prepared), \
                patch("websockets.sync.client.ClientConnection", WS):
            with self.assertRaises(outbound.RelayDenied):
                with outbound.control_link(CONFIG, cancel=stop):
                    self.fail("shutdown cannot leave an open runtime path")
        self.assertTrue(stopped_at_context.is_set())
        self.assertEqual(server.recv(32), b"")

    def test_outbound_lifespan_starts_and_stops_without_opening_route(self):
        events=[]
        empty=PrivateOwnerDelivery(None)
        class RuntimeStub:
            def start(self): events.append("start")
            def stop(self): events.append("stop")
        async def existing_crypto(scope, receive, send):
            self.assertEqual(scope["type"],"lifespan")
            events.append((await receive())["type"])
            events.append((await receive())["type"])
        app=PrivateApp(existing_crypto,empty,RuntimeStub())
        async def drive():
            parts=iter([{"type":"lifespan.startup"},{"type":"lifespan.shutdown"}])
            async def receive(): return next(parts)
            async def send(value): events.append(value)
            await app({"type":"lifespan"},receive,send)
            await app({"type":"http","raw_path":ROUTE},receive,send)
        asyncio.run(drive())
        self.assertEqual(events[:4],["start","lifespan.startup","stop","lifespan.shutdown"])
        self.assertEqual(events[4]["status"],404)


if __name__ == "__main__":
    unittest.main()
