from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app


def test_health_reports_v14_build_and_storage_flags(monkeypatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    client = TestClient(app)

    response = client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["build"] == "v1.31-production-readiness"
    assert "storage_flags" in body
    assert set(body["storage_flags"]).issuperset({"r2", "sql", "d1", "vectorize", "embeddings"})


def test_healthz_is_minimal_for_mast_keepawake(monkeypatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    client = TestClient(app)

    response = client.get("/healthz")

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["app"] == "JH Ops Chat"
    assert body["build"] == "v1.31-production-readiness"
    assert body["free_tier"] is True


def test_immutable_fixture_explicit_hive_identity_and_disabled_dependencies(monkeypatch, tmp_path) -> None:
    from app.core.config import get_settings
    monkeypatch.chdir(tmp_path)
    for k,v in {"APP_NAME":"HIVE","APP_ENV":"test","HIVE_PRODUCTION_ENV_FILE":"/dev/null",
                "DATABASE_ENABLED":"false","D1_ENABLED":"false","VECTORIZE_ENABLED":"false",
                "EMBEDDINGS_ENABLED":"false","AI_SEARCH_ENABLED":"false"}.items():
        monkeypatch.setenv(k,v)
    get_settings.cache_clear()
    try:
        body=TestClient(app).get("/health").json()
        assert body["ok"] is True and body["app"]=="HIVE" and body["env"]=="test"
        assert all(body["storage_flags"][k]["enabled"] is False and body["storage_flags"][k]["configured"] is False for k in ("sql","d1","vectorize","embeddings"))
        assert get_settings().ai_search_enabled is False
    finally:
        get_settings.cache_clear()
