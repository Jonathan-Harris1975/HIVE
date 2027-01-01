from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import Settings
from app.core.sage_only import violations
from app.services.headroom_optimizer import HeadroomOptimizer


def complete(**overrides):
    now = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    tokens = [
        "hive_r2_egress_read_token", "hive_r2_egress_write_token", "hive_d1_egress_token",
        "hive_openrouter_egress_token", "hive_github_read_egress_token",
        "hive_github_archive_egress_token", "hive_github_egress_caller_token",
        "hive_koyeb_read_token", "hive_koyeb_wake_token",
        "hive_service_health_sage_token", "hive_service_policy_sage_token",
        "hive_tavily_egress_caller_token", "hive_secure_cf_sage_token", "hive_embeddings_egress_token",
        "hive_vectorize_read_egress_token", "hive_vectorize_write_egress_token",
        "hive_ai_search_read_egress_token", "hive_ai_search_edit_egress_token",
    ]
    values = {name: chr(97+i)*43 for i,name in enumerate(tokens)}
    cfg = dict(app_env="production", admin_bearer_token="Z"*43, hive_sage_only_required=True,
               hive_r2_egress_enabled=True, hive_d1_egress_enabled=True,
               database_enabled=True, d1_enabled=True, database_backend="d1",
               database_auto_init=False, d1_auto_init=False, hive_openrouter_egress_enabled=True,
               hive_github_read_egress_enabled=True, hive_github_archive_egress_enabled=True,
               hive_github_egress_enabled=True, github_risk_approvals_enabled=True,
               hive_github_owner_sage_enabled=True, hive_koyeb_egress_enabled=True,
               rams_guarded_wake_enabled=True, hive_service_health_sage_enabled=True,
               aims_private_mesh=True, aims_base_url="http://aims.zeroth-kara.internal:3000",
               rams_private_mesh=True, rams_base_url="http://rams.static-helaina.internal:8000",
               hive_chat_tavily_enabled="true", hive_tavily_egress_enabled=True,
               hive_chat_tavily_free_no_overages_key_limit_verified="true",
               hive_chat_tavily_release_expires_at=now, secure_cf_enabled=True,
               secure_cf_free_verified=True, hive_secure_cf_sage_enabled=True,
               embeddings_enabled=True, hive_embeddings_egress_enabled=True,
               vectorize_enabled=True, hive_vectorize_egress_enabled=True,
               hive_vectorize_write_egress_enabled=True, ai_search_enabled=True,
               hive_ai_search_egress_enabled=True, ai_search_manage_source_filter=True,
               hive_ai_search_edit_egress_enabled=True, r2_bucket_repositories="hive-repositories",
               **values)
    cfg.update(overrides)
    return Settings(**cfg)


def test_exact_strict_application_mode(monkeypatch):
    monkeypatch.delenv("HIVE_PAID_AUTHORITY_ENABLED", raising=False)
    assert violations(complete()) == ()


@pytest.mark.parametrize("overrides,expected", [
    ({"hive_r2_egress_enabled": False}, "r2_typed_roles"),
    ({"database_auto_init": True}, "d1_typed_existing_schema"),
    ({"openrouter_api_key": "legacy-provider"}, "legacy_direct_credentials_retired"),
    ({"hive_github_owner_sage_enabled": False}, "github_owner_server_custody"),
    ({"hive_vectorize_write_egress_enabled": False}, "semantic_vector_info_typed_role"),
    ({"hive_koyeb_wake_token": "j"*43}, "distinct_sage_runtime_role_identities"),
    ({"redacted_analysis_paid_enabled": True}, "legacy_analysis_relays_disabled"),
    ({"mast_monitor_mode": "http"}, "ecosystem_private_named_health_and_policy"),
    ({"provider_framework_extra_providers_json": '[{"name":"legacy"}]'}, "no_unscoped_extra_providers"),
])
def test_strict_mixed_scope_and_credentials_denied(overrides,expected):
    assert expected in violations(complete(**overrides))


def test_strict_unverified_offline_optimizer_never_imports(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unverified asset-fetching dependency imported")
    import app.services.headroom_optimizer as module
    monkeypatch.setattr(module, "import_module", forbidden)
    settings = complete(headroom_enabled=True)
    original = [{"role":"user","content":"synthetic text"}]
    r = HeadroomOptimizer(settings).optimise(original,model="synthetic")
    assert r.messages == original and r.skipped_reason == "strict_sage_unverified_offline_assets"
    assert not r.compressed
