"""Exercise the operation-scoped D1 receipt inventory with real SQLite queries."""
import json
import sqlite3
from unittest.mock import Mock

from app.storage.d1 import D1MetadataStore


def test_owner_receipts_beyond_global_recent_limit_are_not_lost():
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("""CREATE TABLE hive_ecosystem_metadata (
        id TEXT PRIMARY KEY, lane TEXT, source_type TEXT, source_id TEXT, metadata_json TEXT)""")
    lane, kind = "github_pr_risk_approvals", "github_pr_risk_approval"
    target = "Jonathan-Harris1975/HIVE#730"
    connection.executemany("INSERT INTO hive_ecosystem_metadata VALUES (?,?,?,?,?)", [
        (f"a-{i:04d}", lane, kind, target, json.dumps({"receipt": i}))
        for i in range(501)
    ] + [
        (f"z-{i:04d}", lane, kind, "Jonathan-Harris1975/HIVE#999", "{}")
        for i in range(600)
    ])
    store = D1MetadataStore(Mock())
    def query(sql, params):
        rows = [dict(item) for item in connection.execute(sql, params)]
        return {"ok": True, "result": [{"success": True, "results": rows}]}
    store.query = Mock(side_effect=query)
    result = store.list_metadata_for_sources(lane=lane, source_type=kind, source_ids={target})
    assert result["ok"] is True
    assert result["count"] == 501
    assert {item["metadata"]["receipt"] for item in result["items"]} == set(range(501))
    assert store.query.call_count == 6
    connection.close()


def test_receipt_inventory_does_not_certify_invalid_or_repeated_provider_page():
    store = D1MetadataStore(Mock())
    lane, kind, source = "github_pr_risk_approvals", "github_pr_risk_approval", "repo#1"
    rows = [{"id": f"id-{i:04d}", "lane": lane, "source_type": kind,
             "source_id": source, "metadata_json": "{}"} for i in range(100)]
    page = {"ok": True, "result": [{"success": True, "results": rows}]}
    store.query = Mock(return_value=page)
    result = store.list_metadata_for_sources(lane=lane, source_type=kind, source_ids={source})
    assert result["ok"] is False
    assert "items" not in result
    assert store.query.call_count == 2
    store.query = Mock(return_value={"ok": True, "result": [{}]})
    assert store.list_metadata_for_sources(lane=lane, source_type=kind, source_ids={source})["ok"] is False


def test_receipt_inventory_never_queries_unrelated_sources_when_cohort_is_empty():
    store = D1MetadataStore(Mock())
    store.query = Mock()
    result = store.list_metadata_for_sources(lane="lane", source_type="kind", source_ids=set())
    assert result["ok"] is True and result["items"] == []
    store.query.assert_not_called()
