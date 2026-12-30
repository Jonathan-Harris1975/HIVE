"""Selected offer-v1 uses no durable work until an exact owner offer."""
from contextlib import contextmanager
from dataclasses import replace
import json
import unittest

from browser_approval import ApprovalWindow
from ingestion_claims import json_bytes
from lifecycle_guard import AdmissionFence
from owner_outbound import Runtime, RelayDenied
from work_custody import WorkCustody, OWNER_FLAG
import test_owner_delivery as existing
import test_owner_outbound as out
from test_work_custody import KEY, CTRL, PEER, EPOCH, DRAIN

class Ledger:
    def __init__(self):
        self.rows = {}
    def __call__(self, path, token, raw):
        assert token == KEY and path.endswith('/begin')
        doc = json.loads(raw)
        assert set(doc) == {"version","service","lane","bootId","epochId","workId","deliveryId"}
        assert doc["deliveryId"] == existing.DELIVERY
        assert not any(row['deliveryId'] == doc['deliveryId'] for row in self.rows.values())
        self.rows[doc["workId"]] = doc
        return json_bytes({**doc,"ok":True,"state":"admitted"})

def gate(ledger):
    f = AdmissionFence("vault-crypto", CTRL, peer_credential=PEER,
                       work_custody=WorkCustody("vault-crypto",KEY,request=ledger),
                       owner_receipts=True)
    assert f.transition("open",f.boot_id,EPOCH,True)
    return f

def offer(**adjust):
    return json_bytes({"type":"offer","instance":out.INST,"delivery_id":existing.DELIVERY,
                       "offer_id":"e"*32,"epoch":"b"*32,"expires_at":out.WALL+10}|adjust).decode("ascii")

class Channel:
    def __init__(self, frames, before=None):
        self.frames=list(frames); self.before=before; self.messages=[]
    def live(self): return bool(self.frames)
    def read(self,timeout):
        if self.before: self.before(); self.before=None
        return self.frames.pop(0)
    def send(self,frame): self.messages.append(json.loads(frame))
    @contextmanager
    def __call__(self,*_,**__): yield self

class OwnerReceiptTests(unittest.IsolatedAsyncioTestCase):
    def worker(self, ledger, fence, channel, release=lambda _:None, upload=lambda *_:None):
        return Runtime(replace(out.CONFIG,owner_receipts=True),release,control=channel,upload=upload,
                       clock=lambda:out.WALL,fence=fence)

    async def test_zero_request_reconnect_and_freeze_never_admit(self):
        ledger=Ledger(); f=gate(ledger)
        for _ in range(5):
            ch=Channel([])
            w=self.worker(ledger,f,ch)
            self.assertIsNone(w.one())
            self.assertEqual(ch.messages,[])
        self.assertTrue(f.transition("drain",f.boot_id,DRAIN,True))
        self.assertTrue(f.snapshot(True)["locally_drained"])
        self.assertFalse(ledger.rows)
        with self.assertRaises(RelayDenied): self.worker(ledger,f,Channel([offer()])).one()
        self.assertFalse(ledger.rows)

    async def test_freeze_after_offer_before_local_admission_no_effect(self):
        ledger=Ledger(); f=gate(ledger)
        ch=Channel([offer(),out.message()],before=lambda:f.transition("drain",f.boot_id,DRAIN,True))
        with self.assertRaises(RelayDenied): self.worker(ledger,f,ch).one()
        self.assertEqual(ch.messages,[])
        self.assertFalse(ledger.rows)

    async def test_exact_offer_dispatch_and_upload_holds_for_independent_browser_receipt(self):
        ledger=Ledger(); f=gate(ledger); ch=Channel([offer(),out.message()])
        calls=[]
        # Ensure second frame still has an active socket when read.
        ch.live=lambda:True
        def release(delivery):
            self.assertEqual(len(ledger.rows),1); calls.append(delivery)
            return out.BLOB, ApprovalWindow(1,out.WALL+10)
        self.assertTrue(self.worker(ledger,f,ch,release,lambda *_: calls.append("upload")).one())
        self.assertEqual(calls,[existing.DELIVERY,"upload"])
        row=next(iter(ledger.rows.values()))
        self.assertEqual(ch.messages,[{"type":"accept","offer_id":"e"*32,**row}])
        self.assertEqual(f.snapshot(True)["active"],0)
        # No role-issued terminal: independent evidence must settle this row.
        self.assertEqual(len(ledger.rows),1)

    async def test_ambiguous_or_mismatched_dispatch_never_calls_release(self):
        for changed in ([],[out.message(delivery_id="0"*32)],[offer()]):
            ledger=Ledger(); f=gate(ledger); ch=Channel([offer(),*changed])
            def live(): return bool(ch.frames) or len(ch.messages)==0
            ch.live=live
            with self.assertRaises(RelayDenied):
                self.worker(ledger,f,ch,lambda _:self.fail("no release")).one()
            self.assertEqual(len(ledger.rows),1)
            self.assertEqual(f.snapshot(True)["active"],0)

    async def test_inbound_binds_before_consumption_and_emits_internal_identity(self):
        ledger=Ledger(); f=gate(ledger)
        existing.RuntimeTest.setUpClass()
        self.addCleanup(existing.RuntimeTest.tearDownClass)
        fixture=existing.RuntimeTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.release.fence=f
        events,_=await fixture.request()
        self.assertEqual(events[0]["status"],200)
        row=next(iter(ledger.rows.values()))
        h=dict(events[0]["headers"])
        self.assertEqual(h[b"x-vault-work-id"].decode(),row["workId"])
        self.assertEqual(h[b"x-vault-work-epoch-id"].decode(),row["epochId"])
        self.assertEqual(h[b"x-vault-boot-id"].decode(),row["bootId"])
        self.assertEqual(row["deliveryId"],existing.DELIVERY)


if __name__ == "__main__":
    unittest.main()
