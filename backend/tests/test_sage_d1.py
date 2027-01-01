import json
import sqlite3

import httpx
import pytest

from app.core.config import Settings
from app.storage import sage_d1
from app.storage.d1 import D1MetadataStore, RecoveryD1Store
from app.storage.d1_sql_client import D1Connection, D1DatabaseError
from app.storage.sql_store import SqlStore


def cfg(**kw):
    return Settings(d1_enabled=True,d1_database_id="metadata-db",database_enabled=True,database_backend="d1",
                    database_d1_database_id="sql-db",hive_d1_egress_enabled=True,hive_d1_egress_token="c"*43,**kw)


def test_named_operations_and_scopes():
    p=sage_d1.prepare("metadata",{"sql":"SELECT 1 AS ok","params":[]})
    assert p["database"]=="metadata" and p["statements"][0]["operation"].startswith("metadata.")
    assert "SELECT" not in json.dumps(p)
    for role,sql,params in [("metadata","DELETE FROM hive_ecosystem_metadata",[]),
                            ("metadata","DELETE FROM hive_ecosystem_metadata WHERE lane = ?",["ops_events"]),
                            ("sql",'DELETE FROM "hive_messages"',[]),
                            ("sql","SELECT 1 AS ok",[]),
                            ("metadata","SELECT 1 AS ok",[1]),
                            ("metadata","SELECT 1 AS ok; SELECT 2",[])]:
        with pytest.raises(sage_d1.SageD1Error):
            sage_d1.prepare(role,{"sql":sql,"params":params})


def test_selected_exact_transport_atomic_payload_no_direct_retry(monkeypatch):
    calls=[]
    def handle(r):
        calls.append(r)
        assert str(r.url)==sage_d1.URL and r.headers["authorization"]=="Bearer "+"c"*43
        body=json.loads(r.content)
        assert body["database"]=="sql" and len(body["statements"])==2
        assert all(set(x)=={"operation","params"} for x in body["statements"])
        return httpx.Response(200,headers={"X-SAGE-D1-Contract":"hive-d1-v1"},json={"success":True,"result":[{"success":True,"meta":{"changes":1},"results":[]},{"success":True,"meta":{"changes":1},"results":[]}]})
    original=httpx.Client
    monkeypatch.setattr(httpx,"Client",lambda **kw:original(transport=httpx.MockTransport(handle),**kw))
    connection=D1Connection(account_id="old-account",database_id="old-db",api_key="not-forwarded",sage_selected=True,sage_token="c"*43)
    c=connection.cursor()
    c.execute("DELETE FROM hive_messages WHERE conversation_id=?",["conversation"])
    c.execute("DELETE FROM hive_conversations WHERE id=?",["conversation"])
    assert len(connection.commit())==2 and len(calls)==1
    c.execute('DELETE FROM "hive_messages"')
    with pytest.raises(D1DatabaseError):
        connection.commit()
    assert len(calls)==1
    assert connection.commit()==[]


def test_d1_disabled_admin_paths_fail_closed():
    s=cfg(d1_account_id="legacy")
    store=D1MetadataStore(s)
    assert store.enabled
    assert not store.preview_database("database-hive")["ok"]
    assert not store.reset_configured_databases(["database-hive"])["ok"]
    assert not SqlStore(s).reset_all_data()["ok"]
    assert RecoveryD1Store(s,"HIVE-UI").sage_role=="recovery_hive_ui"


def test_app_actual_queries_with_local_sqlite_atomic_emulator(monkeypatch):
    # The original SQL is executed only in this local in-memory emulator;
    # prepare() first proves each exact query has the right named operation.
    dbs={}
    requests=[]
    def emulate(role,token,payload,timeout):
        typed=sage_d1.prepare(role,payload)
        requests.append(typed)
        db=dbs.setdefault(role,sqlite3.connect(":memory:"))
        db.row_factory=sqlite3.Row
        results=[]
        try:
            for s in payload.get("batch",[payload]):
                c=db.execute(s["sql"],s["params"])
                rows=[dict(r) for r in c.fetchall()] if c.description else []
                results.append({"success":True,"results":rows,"meta":{"changes":max(c.rowcount,0)}})
            db.commit()
            return results
        except Exception:
            db.rollback()
            raise
    monkeypatch.setattr(sage_d1,"request",emulate)
    s=cfg()
    metadata=D1MetadataStore(s)
    assert metadata.init_schema()["ok"]
    assert metadata.ping_write()["ok"]
    assert metadata.upsert_metadata(item_id="test",lane="audits",source_type="report",source_id="1",title="synthetic",url=None,metadata={})["ok"]
    assert metadata.list_metadata(lane="audits",source_type="report")["ok"]
    assert metadata.list_metadata()["ok"]
    assert metadata.list_metadata_for_sources(lane="audits",source_type="report",source_ids={"1"})["ok"]
    assert metadata.get_metadata(item_id="test")["ok"]
    assert metadata.search_metadata(query="synthetic")["ok"]
    assert metadata.search_metadata(query="synthetic",lane="audits")["ok"]
    assert metadata.delete_metadata_ids(["test"])["ok"]
    assert RecoveryD1Store(s,"RAMS").init_schema()["ok"]
    sql=SqlStore(s)
    assert sql.init_schema()["ok"]
    assert sql.ping_write()["ok"]
    assert sql.record_chat(conversation_id="test",mode="chat",user_message="synthetic question",assistant_reply="synthetic reply",model_used="m",provider="p",usage={"total_tokens":2,"cost":0})["ok"]
    assert sql.list_conversations()["ok"]
    assert sql.get_conversation("test")["ok"]
    assert sql.rename_conversation("test","new title")["ok"]
    assert sql.conversation_auto_title_state("test")["ok"]
    assert sql.record_file_chunks(object_key="test.txt",chunks=[{"chunk_index":0,"content":"synthetic"}])["ok"]
    listed=sql.list_file_chunks(object_key="test.txt",include_content=True)
    assert listed["ok"] and listed["count"]==1
    assert sql.list_file_chunks(object_key="test.txt",include_content=False)["ok"]
    assert sql.search_file_chunks(query="synthetic",object_key="test.txt")["ok"]
    assert sql.search_file_chunks(query="")["ok"]
    assert sql.get_file_chunks_by_ids(chunk_ids=[listed["chunks"][0]["id"]],object_key="test.txt",include_content=False)["ok"]
    assert sql.get_file_chunks_by_ids(chunk_ids=[listed["chunks"][0]["id"]])["ok"]
    assert sql.cost_summary(since="2020",until="2030")["ok"]
    assert sql.cost_summary()["ok"]
    assert sql.model_governance_audit(since="2020")["ok"]
    assert sql.cleanup_test_records(object_key_prefix="test",dry_run=True)["ok"]
    assert sql.delete_conversation("test")["ok"]
    assert any(len(p["statements"])>1 for p in requests)
    assert all("sql" not in stmt for q in requests for stmt in q["statements"])


def test_selected_d1_rejects_retained_provider_token():
    assert not sage_d1.configured(cfg(d1_api_key="synthetic-legacy-provider-token"))


def test_persistent_ops_inbox_clear_uses_exact_named_operation_and_keeps_other_lanes(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import create_app
    from app.services.ops_events import clear_ops_events_for_tests

    clear_ops_events_for_tests()
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.row_factory = sqlite3.Row
    calls = []

    def emulate(role, token, payload, timeout):
        assert role == "metadata"
        typed = sage_d1.prepare(role, payload)
        calls.append(typed)
        assert all("sql" not in statement for statement in typed["statements"])
        results = []
        for statement in payload.get("batch", [payload]):
            cursor = db.execute(statement["sql"], statement["params"])
            rows = [dict(row) for row in cursor.fetchall()] if cursor.description else []
            results.append({"success": True, "results": rows, "meta": {"changes": max(cursor.rowcount, 0)}})
        db.commit()
        return results

    monkeypatch.setattr(sage_d1, "request", emulate)
    s = cfg(app_env="test", admin_bearer_token="synthetic-admin-token-long-enough")
    metadata = D1MetadataStore(s)
    assert metadata.init_schema()["ok"]
    for item_id, lane in [
        ("ops-event:one", "ops_events"),
        ("ops-event:two", "ops_events"),
        ("non-event", "ops_events"),
        ("ops-event:other-lane", "audits"),
        ("hive-work-gate:v1", "hive_work_custody"),
    ]:
        assert metadata.upsert_metadata(item_id=item_id, lane=lane, source_type="synthetic", source_id="test",
                                         title="fixture", url=None, metadata={})["ok"]
    client = TestClient(create_app(s))
    assert client.delete("/v1/system/ops-events?clear_all=true").status_code == 401
    before = len(calls)
    result = client.delete("/v1/system/ops-events?clear_all=true",
                           headers={"Authorization": "Bearer synthetic-admin-token-long-enough"})
    assert result.status_code == 200, result.text
    assert result.json()["ok"] is True
    assert len(calls) == before + 1
    assert calls[-1]["database"] == "metadata"
    assert calls[-1]["statements"][0]["params"] == []
    assert [row[0] for row in db.execute("SELECT id FROM hive_ecosystem_metadata ORDER BY id")] == [
        "hive-work-gate:v1", "non-event", "ops-event:other-lane"
    ]
    clear_ops_events_for_tests()
    db.close()
