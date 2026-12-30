"""No provider, keys or production credentials: durable ledger fixtures."""
import asyncio
from contextlib import contextmanager
import json
from pathlib import Path
import threading
import unittest

from crypto_bootstrap import BootstrapDenied, clean_env
from lifecycle_guard import AdmissionFence, FLAG, CREDENTIAL as LIFECYCLE, PEER_CREDENTIAL
from owner_outbound import Runtime
from work_custody import WorkCustody, Work, CustodyDenied, PREFIX, ENABLE, CREDENTIAL
import test_crypto_service as crypto_fixture
import test_transport_service as transport_fixture
import test_owner_outbound as outbound_fixture
import test_owner_delivery as delivery_fixture

KEY = "A" * 43
CTRL = "B" * 43
PEER = "C" * 43
EPOCH = "d" * 32
DRAIN = "e" * 32


class Authority:
    def __init__(self):
        self.rows = {}
        self.calls = []
        self.lose_begin = False
        self.lose_finish = False

    def __call__(self, path, token, body):
        assert token == KEY
        doc = json.loads(body)
        assert set(doc) == {"version", "service", "lane", "bootId", "epochId", "workId"} | (
            {"terminal"} if path.endswith("/finish") else set())
        assert path == PREFIX + "/" + doc["service"] + ("/finish" if "terminal" in doc else "/begin")
        self.calls.append(doc)
        identity = doc["workId"]
        if "terminal" not in doc:
            assert identity not in self.rows
            self.rows[identity] = {**doc, "state": "admitted"}
            if self.lose_begin:
                raise OSError("synthetic lost response")
        else:
            row = self.rows[identity]
            assert row["state"] == "admitted"
            assert row["epochId"] == doc["epochId"] and row["bootId"] == doc["bootId"]
            if self.lose_finish:
                raise OSError("synthetic lost request")
            row.update(terminal=doc["terminal"], state="finished")
        return json.dumps({**self.rows[identity], "ok": True}).encode("ascii")


def fence(service, authority):
    gate = AdmissionFence(service, CTRL, peer_credential=PEER,
                          work_custody=WorkCustody(service, KEY, request=authority))
    assert gate.transition("open", gate.boot_id, EPOCH, True)
    return gate


class WorkTests(unittest.IsolatedAsyncioTestCase):
    async def test_bootstrap_projection_is_narrow_and_flag_selection_fails_closed(self):
        pub, sec = Path("/fixture/public"), Path("/fixture/secret")
        values = {FLAG: "1", LIFECYCLE: CTRL, PEER_CREDENTIAL: PEER, ENABLE: "1", CREDENTIAL: KEY,
                  "ARBITRARY_API_KEY": "sentinel"}
        clean = clean_env(values, pub, sec)
        self.assertEqual({k: clean[k] for k in values if k != "ARBITRARY_API_KEY"},
                         {k: v for k, v in values.items() if k != "ARBITRARY_API_KEY"})
        self.assertNotIn("ARBITRARY_API_KEY", clean)
        self.assertNotIn(CREDENTIAL, clean_env({CREDENTIAL: KEY}, pub, sec))
        for changed in ({FLAG: "0"}, {FLAG: "malformed"}, {ENABLE: "malformed"}, {CREDENTIAL: ""}):
            gate = AdmissionFence.from_env(clean_env({**values, **changed}, pub, sec), "vault-crypto")
            self.assertIsNotNone(gate)
            self.assertFalse(gate.transition("open", gate.boot_id, EPOCH, True))
            self.assertIsNone(gate.admit("seal"))
        for changed in ({CREDENTIAL: CTRL}, {PEER_CREDENTIAL: KEY}, {"ARBITRARY_API_KEY": KEY}):
            with self.assertRaises(BootstrapDenied):
                clean_env({**values, **changed}, pub, sec)
            gate = AdmissionFence.from_env({**values, **changed}, "vault-crypto")
            self.assertFalse(gate.transition("open", gate.boot_id, EPOCH, True))
        self.assertIsNone(AdmissionFence.from_env({}, "vault-crypto"))

    async def test_strict_scope_and_receipt_no_ambiguous_finish(self):
        ledger = Authority()
        client = WorkCustody("vault-crypto", KEY, request=ledger)
        wrong = Work("vault-transport", "transport", "1"*32, "2"*32, "3"*32)
        with self.assertRaises(CustodyDenied):
            client.begin(wrong)
        self.assertEqual(ledger.calls, [])
        gate = fence("vault-crypto", ledger)
        self.assertFalse(gate.enter("seal"))  # no local-only bypass
        self.assertIsNone(gate.admit("transport"))
        work = gate.admit("seal")
        self.assertIsNotNone(work)
        ledger.lose_finish = True
        gate.settle(work, "confirmed")
        self.assertEqual(gate.snapshot(True)["active"], 0)
        self.assertEqual(ledger.rows[work.work]["state"], "admitted")
        self.assertEqual(len(ledger.calls), 2)
        self.assertTrue(gate.transition("drain", gate.boot_id, DRAIN, True))
        self.assertTrue(gate.snapshot(True)["locally_drained"])
        self.assertFalse(gate.snapshot(True)["provider_pause_safe"])
        replacement = fence("vault-crypto", ledger)
        self.assertNotEqual(replacement.boot_id, gate.boot_id)
        self.assertEqual(ledger.rows[work.work]["state"], "admitted")

    async def test_ambiguous_begin_denies_before_crypto_body_or_external_effect(self):
        ledger = Authority()
        ledger.lose_begin = True
        fixture = crypto_fixture.CryptoGateTests()
        fixture.setUp()
        app = fixture.service()
        app.fence = fence("vault-crypto", ledger)
        read = []
        self.assertEqual((await crypto_fixture.request(app, called=read))[0], 503)
        self.assertEqual(read, [])
        self.assertEqual(fixture.trace, [])
        self.assertEqual(len(ledger.calls), 1)
        self.assertEqual(next(iter(ledger.rows.values()))["state"], "admitted")
        self.assertEqual(app.fence.snapshot(True)["active"], 0)

    async def test_crypto_confirmed_and_invalid_body_settle_but_remote_failure_holds(self):
        for mode, status, terminal in (("valid", 201, "confirmed"), ("invalid", 401, "no_effect"), ("unknown", 503, None)):
            ledger = Authority()
            fixture = crypto_fixture.CryptoGateTests()
            fixture.setUp()
            app = fixture.service()
            app.fence = fence("vault-crypto", ledger)
            if mode == "unknown":
                fixture.transport.restored = b"incorrect"
            opts = {"payload": b"!" + crypto_fixture.FIXTURE[1:], "custom": crypto_fixture.headers()} if mode == "invalid" else {}
            self.assertEqual((await crypto_fixture.request(app, **opts))[0], status)
            row = next(iter(ledger.rows.values()))
            self.assertEqual(row.get("terminal"), terminal)
            self.assertEqual(row["state"], "admitted" if terminal is None else "finished")
            self.assertEqual(app.fence.snapshot(True)["active"], 0)
            self.assertFalse(app.fence.snapshot(True)["provider_pause_safe"])

    async def test_cancellation_during_admit_never_dispatches_or_finishes(self):
        ledger = Authority()
        entered, release = threading.Event(), threading.Event()
        def paused(path, token, body):
            receipt = ledger(path, token, body)
            entered.set()
            release.wait(2)
            return receipt
        gate = fence("vault-crypto", paused)
        task = asyncio.create_task(gate.admit_async("seal"))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(gate.snapshot(True)["active"], 1)
            self.assertTrue(gate.transition("drain", gate.boot_id, DRAIN, True))
            self.assertIsNone(gate.admit("seal"))
        finally:
            release.set()
        for _ in range(50):
            if not gate.snapshot(True)["active"]:
                break
            await asyncio.sleep(.01)
        self.assertEqual(gate.snapshot(True)["active"], 0)
        self.assertEqual(len(ledger.calls), 1)
        self.assertEqual(next(iter(ledger.rows.values()))["state"], "admitted")

    async def test_transport_adapter_error_holds_after_local_drain(self):
        ledger = Authority()
        fixture = transport_fixture.TransportApp()
        await fixture.asyncSetUp()
        self.addCleanup(fixture.doCleanups)
        fixture.app.fence = fence("vault-transport", ledger)
        self.assertEqual((await fixture.call())[0], 200)
        self.assertEqual(next(iter(ledger.rows.values()))["terminal"], "confirmed")
        async def uncertain(*args):
            raise ValueError("synthetic unknown adapter result")
        fixture.app.adapter = uncertain
        self.assertEqual((await fixture.call())[0], 503)
        records = list(ledger.rows.values())
        self.assertEqual(records[1]["state"], "admitted")
        self.assertTrue(fixture.app.fence.transition("drain", fixture.app.fence.boot_id, DRAIN, True))
        self.assertTrue(fixture.app.fence.snapshot(True)["locally_drained"])
        self.assertFalse(fixture.app.fence.snapshot(True)["provider_pause_safe"])

    async def test_owner_inbound_consumption_and_outbound_no_frame_remain_held(self):
        ledger = Authority()
        gate = fence("vault-crypto", ledger)
        delivery_fixture.RuntimeTest.setUpClass()
        self.addCleanup(delivery_fixture.RuntimeTest.tearDownClass)
        f = delivery_fixture.RuntimeTest()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.release.fence = gate
        # Simulated exact owner response still cannot assert the browser received bytes.
        events, _ = await f.request()
        self.assertEqual(events[0]["status"], 200)
        self.assertEqual(next(iter(ledger.rows.values()))["state"], "admitted")

        @contextmanager
        def control(*_, **__):
            class Closed:
                def live(self): return False
            yield Closed()
        worker = Runtime(outbound_fixture.CONFIG, lambda _: self.fail("Unexpected release"),
                         control=control, clock=lambda: outbound_fixture.WALL, fence=gate)
        self.assertIsNone(await asyncio.to_thread(worker.one))
        self.assertEqual(len(ledger.rows), 2)
        self.assertTrue(all(r["state"] == "admitted" for r in ledger.rows.values()))
        self.assertEqual(gate.snapshot(True)["active"], 0)
        self.assertFalse(gate.snapshot(True)["provider_pause_safe"])

    async def test_malformed_or_mismatched_durable_receipt_is_never_admission(self):
        for raw in (b"{}", b'{"ok":true,"ok":true}', b"x"*1025):
            gate = fence("vault-crypto", lambda *args: raw)
            self.assertIsNone(gate.admit("seal"))
            self.assertEqual(gate.snapshot(True)["active"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
