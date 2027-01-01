"""Strict application-level SAGE routing admission. No host firewall claim."""
from __future__ import annotations

import os
import re

from app.core.config import Settings
from app.services import sage_github_archive, sage_github_read, sage_koyeb, sage_openrouter
from app.services import sage_semantic, sage_service_health, secure_cloudflare
from app.services.tavily_public_search import released_key
from app.storage import sage_d1, sage_r2

TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}")


def _value(settings: Settings, key: str) -> str:
    value = getattr(settings, key, "")
    if hasattr(value, "get_secret_value"):
        value = value.get_secret_value()
    return str(value or "").strip()


def violations(s: Settings) -> tuple[str, ...]:
    if not s.hive_sage_only_required:
        return ()
    bad: list[str] = []
    def require(ok: bool, reason: str) -> None:
        if not ok:
            bad.append(reason)

    require(s.app_env.lower() == "production", "strict_mode_requires_production")
    require(s.hive_r2_egress_enabled and sage_r2.configured(s, True)
            and sage_r2.configured(s, False), "r2_typed_roles")
    require(s.hive_d1_egress_enabled and sage_d1.configured(s)
            and s.d1_enabled and s.database_enabled and s.database_backend == "d1"
            and not s.database_auto_init and not s.d1_auto_init, "d1_typed_existing_schema")
    require(s.hive_openrouter_egress_enabled and sage_openrouter.configured(s), "model_typed_role")
    require(s.hive_github_read_egress_enabled and sage_github_read.configured(s)
            and s.hive_github_archive_egress_enabled and sage_github_archive.configured(s)
            and s.hive_github_egress_enabled
            and TOKEN.fullmatch(s.hive_github_egress_caller_token.get_secret_value()) is not None,
            "github_typed_read_archive_status_roles")
    require(not s.github_risk_approvals_enabled or s.hive_github_owner_sage_enabled,
            "github_owner_server_custody")
    require(s.hive_koyeb_egress_enabled and sage_koyeb.configured(s, wake=True)
            and sage_koyeb.configured(s, wake=False) and s.rams_guarded_wake_enabled,
            "koyeb_scoped_roles_and_independent_rams_wake")
    require(s.hive_service_health_sage_enabled and sage_service_health.configured(s)
            and sage_service_health.configured(s, policy=True)
            and s.aims_private_mesh and s.rams_private_mesh and s.mast_monitor_mode in {"auto","r2","koyeb"},
            "ecosystem_private_named_health_and_policy")
    if s.hive_chat_tavily_enabled == "true":
        require(s.hive_tavily_egress_enabled and released_key(s) is not None, "tavily_typed_free_role")
    if s.secure_cf_enabled:
        require(s.hive_secure_cf_sage_enabled and secure_cloudflare.configuration(s) == "ready",
                "secure_cf_typed_free_role")
    require(not s.redacted_analysis_enabled and not s.redacted_analysis_paid_enabled,
            "legacy_analysis_relays_disabled")
    for active, operations in (
        (s.embeddings_enabled, ("embed",)),
        (s.vectorize_enabled, ("vector_info", "vector_query", "vector_upsert", "vector_delete")),
        (s.ai_search_enabled, ("search_list", "search_info", "search_stats", "search_query")),
        (s.ai_search_enabled and s.ai_search_manage_source_filter, ("source_filter",)),
    ):
        if active:
            require(all(sage_semantic.configured(s, op) for op in operations),
                    "semantic_"+operations[0]+"_typed_role")
    # Retire old provider/inbound production-compression credentials. New
    # server-only role identities do not replace any broad provider keys.
    old = ("cf_r2_access_key_id", "cf_r2_secret_access_key", "r2_read_access_key_id",
           "r2_read_secret_access_key", "d1_api_key", "openrouter_api_key", "leanctx_api_key",
           "context_gateway_api_key", "github_token", "koyeb_token", "embeddings_api_token",
           "vectorize_api_token", "ai_search_api_token", "secure_cf_api_token",
           "hive_chat_tavily_api_key", "hive_chat_tavily_verified_key_sha256", "aims_api_key",
           "rams_api_key", "rams_readiness_bearer_token", "rams_health_bearer_token",
           "mast_admin_token", "redacted_analysis_service_token",
           "redacted_analysis_paid_service_token", "database_url", "database_password")
    require(not any(_value(s, name) for name in old), "legacy_direct_credentials_retired")
    require(not any(name.startswith("HIVE_PAID_AUTHORITY_") and name!="HIVE_PAID_AUTHORITY_ENABLED"
                    and value.strip() for name,value in os.environ.items())
            and os.environ.get("HIVE_PAID_AUTHORITY_ENABLED","false").lower()!="true",
            "production_paid_authority_inactive")
    # The account may retain public non-secret URL defaults solely for legacy
    # mode. Strict selection must not permit arbitrary extra provider adapters.
    require(s.provider_framework_extra_providers_json.strip() in {"", "[]"},
            "no_unscoped_extra_providers")
    names = [k for k in type(s).model_fields if k.startswith("hive_")
             and k.endswith(("_egress_token","_egress_caller_token","_sage_token",
                             "_koyeb_read_token","_koyeb_wake_token","_egress_read_token",
                             "_egress_write_token"))]
    values = [_value(s,k) for k in names if _value(s,k)]
    require(len(values) == len(set(values)) and all(TOKEN.fullmatch(v) for v in values)
            and s.admin_bearer_token not in values, "distinct_sage_runtime_role_identities")
    return tuple(bad)
