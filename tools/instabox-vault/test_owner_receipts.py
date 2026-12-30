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


class BootProofTests(unittest.IsolatedAsyncioTestCase):
    async def test_exact_signed_closed_boot_auth_and_active_drain_boundary(self):
        import hmac
        from lifecycle_guard import ROOT
        from transport_service import Service
        from test_lifecycle_guard import call
        from work_custody import encode
        path = ROOT + b"/boot-custody-proof/" + b"a"*32
        for role in ("vault-crypto","vault-transport"):
            # No provider calls: proof uses distinct role-scoped key in memory.
            key=KEY if role=="vault-crypto" else "T"*43
            custody=WorkCustody(role,key,request=lambda *_: self.fail("proof never calls authority"))
            f=AdmissionFence(role,CTRL,work_custody=custody,wall=lambda: 1800000000.125)
            app=Service(object(),fence=f)
            self.assertEqual((await call(app,path,token=key))[0],401)
            self.assertEqual((await call(app,path,token=CTRL,query=b"nonce=evil"))[0],404)
            self.assertEqual((await call(app,path,token=CTRL,extra=[(b"authorization",b"duplicate")]))[0],401)
            status,proof=await call(app,path,token=CTRL)
            self.assertEqual(status,200)
            mac=proof.pop("proof")
            self.assertEqual(proof,{"version":1,"role":role,"requestId":"a"*32,"bootId":f.boot_id,
                "localIntentId":None,"phase":"boot_closed","admission":"closed","configured":True,
                "active":0,"observedAt":"2027-01-15T08:00:00.125Z"})
            self.assertEqual(mac,hmac.digest(key.encode(),b"vault-boot-custody-proof/v1\n"+encode(proof),"sha256").hex())
            self.assertNotEqual(mac,hmac.digest(CTRL.encode(),b"vault-boot-custody-proof/v1\n"+encode(proof),"sha256").hex())
            self.assertNotIn(key,json.dumps(proof))
            self.assertIsNone(f.boot_custody_proof("b"*32,False))
            self.assertTrue(f.transition("open",f.boot_id,EPOCH,True))
            self.assertEqual((await call(app,path,token=CTRL))[0],409)
            self.assertTrue(f.transition("drain",f.boot_id,DRAIN,True))
            self.assertEqual((await call(app,path,token=CTRL))[1]["localIntentId"],DRAIN)
            self.assertEqual((await call(app,path,token=CTRL))[1]["phase"],"drain")

    async def test_unconfigured_or_non_durable_proof_never_available(self):
        from lifecycle_guard import ROOT
        from transport_service import Service
        from test_lifecycle_guard import call
        f=AdmissionFence("vault-transport",CTRL)
        path=ROOT+b"/boot-custody-proof/"+b"a"*32
        self.assertEqual((await call(Service(object(),fence=f),path,token=CTRL))[0],409)


if __name__ == "__main__":
    unittest.main()
