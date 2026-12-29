"""Synthetic lifecycle boundary checks: no live files, keys, or provider."""
import asyncio
import json
import threading
import unittest
from contextlib import contextmanager

import test_crypto_service as crypto_fixture
import test_owner_delivery as delivery_fixture
import test_owner_outbound as outbound_fixture
import test_transport_service as transport_fixture
from crypto_service import CryptoService
from lifecycle_guard import CREDENTIAL, FLAG, ROOT, AdmissionFence
from owner_delivery import PrivateOwnerDelivery
from owner_outbound import RelayDenied, Runtime
from private_app import PrivateApp
from transport_service import Service

VALUE = "L" * 43
INTENT = "a" * 32
DRAIN = "b" * 32


async def call(app, path=ROOT, method="GET", *, token=VALUE, body=None, extra=(), query=b""):
    sent = []
    data = json.dumps(body).encode("ascii") if body is not None else b""
    headers = [(b"authorization", ("Bearer " + token).encode("ascii")), *extra]
    if body is not None:
        headers += [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode())]

    async def receive():
        return {"type": "http.request", "body": data}

    async def send(event):
        sent.append(event)

    await app({"type": "http", "raw_path": path, "method": method,
               "query_string": query, "headers": headers}, receive, send)
    return sent[0]["status"], json.loads(sent[1]["body"])


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_off_identity_and_boot_bound_drain_routes(self):
        self.assertIsNone(AdmissionFence.from_env({}, "vault-crypto"))
        disabled = Service(None)
        self.assertEqual((await call(disabled))[0], 404)
        invalid = AdmissionFence.from_env({FLAG: "1", CREDENTIAL: VALUE,
                                          "HIVE_VAULT_TRANSPORT_CALLER_TOKEN": VALUE}, "vault-transport")
        self.assertFalse(invalid.enter("transport"))
        self.assertEqual((await call(Service(object(), fence=invalid)))[0], 503)
        fence = AdmissionFence.from_env({FLAG: "1", CREDENTIAL: VALUE}, "vault-transport")
        app = Service(object(), fence=fence)
        self.assertEqual((await call(app, token="X" * 43))[0], 401)
        self.assertEqual((await call(app, extra=[(b"authorization", b"duplicate")]))[0], 401)
        self.assertEqual((await call(app, query=b"service=other"))[0], 404)
        initial = (await call(app))[1]
        self.assertEqual(initial["phase"], "boot_closed")
        self.assertFalse(initial["locally_drained"])
        self.assertFalse(initial["provider_pause_safe"])
        request = {"boot_id": fence.boot_id, "intent_id": INTENT}
        self.assertEqual((await call(app, ROOT + b"/open", "POST",
                                     body={**request, "boot_id": "0" * 32}))[0], 409)
        self.assertEqual((await call(app, ROOT + b"/open", "POST", body=request))[0], 200)
        self.assertTrue(fence.enter("transport"))
        drained = (await call(app, ROOT + b"/drain", "POST", body={**request, "intent_id": DRAIN}))[1]
        self.assertEqual(drained["active"], 1)
        self.assertFalse(drained["locally_drained"])
        self.assertFalse(fence.enter("transport"))
        self.assertEqual((await call(app, ROOT + b"/open", "POST",
                                     body={**request, "intent_id": DRAIN}))[0], 409)
        fence.leave("transport")
        final = (await call(app))[1]
        self.assertTrue(final["locally_drained"])
        self.assertFalse(final["provider_pause_safe"])
        self.assertFalse(final["cross_service_ready"])
        self.assertEqual((await call(app, ROOT + b"/open", "POST", body=request))[0], 409)
        replacement = AdmissionFence("vault-transport", VALUE)
        self.assertNotEqual(replacement.boot_id, fence.boot_id)
        self.assertFalse(replacement.enter("transport"))

    async def test_real_crypto_cancel_keeps_common_fence_until_background_effect_settles(self):
        fixture = crypto_fixture.CryptoGateTests()
        fixture.setUp()
        app = fixture.service()
        fence = AdmissionFence("vault-crypto", VALUE)
        app.fence = fence
        self.assertEqual((await crypto_fixture.request(app))[0], 503)
        self.assertEqual(fixture.trace, [])
        self.assertTrue(fence.transition("open", fence.boot_id, INTENT, True))
        entered, finish = threading.Event(), threading.Event()
        original = fixture.transport.put

        def blocked(receipt, data):
            entered.set()
            if not finish.wait(3):
                raise ValueError("Synthetic fixture deadlock")
            return original(receipt, data)

        fixture.transport.put = blocked
        task = asyncio.create_task(crypto_fixture.request(app))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            self.assertTrue(fence.transition("drain", fence.boot_id, DRAIN, True))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(fence.snapshot(True)["active"], 1)
            self.assertFalse(fence.enter("owner-inbound"))
            self.assertFalse(fence.enter("owner-outbound"))
        finally:
            finish.set()
        for _ in range(50):
            if not fence.snapshot(True)["active"]:
                break
            await asyncio.sleep(.01)
        self.assertTrue(fence.snapshot(True)["locally_drained"])
        self.assertFalse(fence.snapshot(True)["provider_pause_safe"])

    async def test_mux_shares_gate_and_closed_owner_release_never_consumes_evidence(self):
        crypto = CryptoService(object())
        delivery = PrivateOwnerDelivery(None)
        worker = Runtime(outbound_fixture.CONFIG, lambda _: None)
        fence = AdmissionFence("vault-crypto", VALUE)
        app = PrivateApp(crypto, delivery, worker, fence=fence)
        self.assertIs(app.crypto.fence, app.delivery.fence)
        self.assertIs(app.delivery.fence, app.outbound.fence)
        self.assertEqual((await call(app))[1]["service"], "vault-crypto")
        # The real delivery entrypoint gates before the one-use evidence lookup.
        delivery_fixture.RuntimeTest.setUpClass()
        self.addCleanup(delivery_fixture.RuntimeTest.tearDownClass)
        f = delivery_fixture.RuntimeTest()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.release.fence = fence
        events, reads = await f.request()
        self.assertEqual(events[0]["status"], 503)
        self.assertEqual(reads, [])
        self.assertFalse(f.used_evidence)

    async def test_real_transport_fixture_rejects_closed_and_holds_fence_through_adapter(self):
        fixture = transport_fixture.TransportApp()
        await fixture.asyncSetUp()
        self.addCleanup(fixture.doCleanups)
        fence = AdmissionFence("vault-transport", VALUE)
        fixture.app.fence = fence
        self.assertEqual((await fixture.call())[0], 503)
        self.assertEqual(fixture.calls, [])
        self.assertTrue(fence.transition("open", fence.boot_id, INTENT, True))
        entered, release = asyncio.Event(), asyncio.Event()

        async def adapter(*args):
            entered.set()
            await release.wait()
            return await fixture.adapter(*args)

        fixture.app.adapter = adapter
        task = asyncio.create_task(fixture.call())
        try:
            await entered.wait()
            self.assertTrue(fence.transition("drain", fence.boot_id, DRAIN, True))
            self.assertEqual(fence.snapshot(True)["active"], 1)
            self.assertFalse(fence.snapshot(True)["locally_drained"])
        finally:
            release.set()
        self.assertEqual((await task)[0], 200)
        self.assertTrue(fence.snapshot(True)["locally_drained"])
        self.assertEqual((await fixture.call())[0], 503)
        self.assertEqual(len(fixture.calls), 1)

    async def test_outbound_session_keeps_guard_until_full_control_and_upload_scope(self):
        fence = AdmissionFence("vault-crypto", VALUE)
        entered, finish = threading.Event(), threading.Event()
        effects = []

        @contextmanager
        def control(_, *, cancel):
            entered.set()
            if not finish.wait(3):
                raise ValueError("Synthetic fixture deadlock")
            yield outbound_fixture.FakeControl(outbound_fixture.message())

        def release(delivery):
            effects.append(delivery)
            raise RelayDenied()

        worker = Runtime(outbound_fixture.CONFIG, release, control=control,
                         clock=lambda: outbound_fixture.WALL, fence=fence)
        with self.assertRaises(RelayDenied):
            worker.one()
        self.assertFalse(entered.is_set())
        self.assertTrue(fence.transition("open", fence.boot_id, INTENT, True))

        def run():
            with self.assertRaises(RelayDenied):
                worker.one()

        task = asyncio.create_task(asyncio.to_thread(run))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            self.assertTrue(fence.transition("drain", fence.boot_id, DRAIN, True))
            self.assertEqual(fence.snapshot(True)["active"], 1)
            with self.assertRaises(RelayDenied):
                worker.one()
        finally:
            finish.set()
        await task
        self.assertEqual(len(effects), 1)
        self.assertTrue(fence.snapshot(True)["locally_drained"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
