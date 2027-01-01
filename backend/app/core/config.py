import re
import secrets
from functools import lru_cache
from typing import Annotated, Any, Literal
from urllib.parse import quote, unquote

from pydantic import AliasChoices, Field, PrivateAttr, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from app.core.governed_repositories import DEFAULT_GITHUB_SOURCES_JSON


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        # pydantic-settings 2.15 applies case sensitivity consistently to init and
        # config-file sources; HIVE intentionally keeps environment-style aliases
        # case-insensitive across settings sources.
        case_sensitive=False,
        extra="ignore",
        populate_by_name=True,
    )

    app_name: str = Field(
        "JH Ops Chat", validation_alias=AliasChoices("APP_NAME", "OPENROUTER_APP_NAME")
    )
    app_env: str = Field("development", validation_alias=AliasChoices("APP_ENV"))
    app_version: str = Field("1.31-production", validation_alias=AliasChoices("APP_VERSION"))
    admin_bearer_token: str = Field(
        "change-me-local-only", validation_alias=AliasChoices("ADMIN_BEARER_TOKEN")
    )
    cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:5173"],
        validation_alias=AliasChoices("CORS_ORIGINS"),
    )
    allowed_hosts: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["*"], validation_alias=AliasChoices("ALLOWED_HOSTS")
    )
    api_docs_enabled: bool = Field(False, validation_alias=AliasChoices("API_DOCS_ENABLED"))
    security_headers_enabled: bool = Field(
        True, validation_alias=AliasChoices("SECURITY_HEADERS_ENABLED")
    )
    request_logging_enabled: bool = Field(
        True, validation_alias=AliasChoices("REQUEST_LOGGING_ENABLED")
    )
    trusted_hosts_enabled: bool = Field(
        True, validation_alias=AliasChoices("TRUSTED_HOSTS_ENABLED")
    )
    max_request_body_bytes: int = Field(
        140 * 1024 * 1024, validation_alias=AliasChoices("MAX_REQUEST_BODY_BYTES")
    )
    production_require_openrouter: bool = Field(
        True, validation_alias=AliasChoices("PRODUCTION_REQUIRE_OPENROUTER")
    )
    production_require_r2: bool = Field(
        True, validation_alias=AliasChoices("PRODUCTION_REQUIRE_R2")
    )
    production_require_database: bool = Field(
        False, validation_alias=AliasChoices("PRODUCTION_REQUIRE_DATABASE")
    )
    readiness_dependency_probes_enabled: bool = Field(
        True, validation_alias=AliasChoices("READINESS_DEPENDENCY_PROBES_ENABLED")
    )
    readiness_dependency_probe_cache_seconds: int = Field(
        30, validation_alias=AliasChoices("READINESS_DEPENDENCY_PROBE_CACHE_SECONDS")
    )

    # Production execution adapter gate. Approval unlocks allow-listed
    # operator-triggered handoff; decision endpoints never auto-run side effects.
    execution_adapters_enabled: bool = Field(
        True, validation_alias=AliasChoices("EXECUTION_ADAPTERS_ENABLED")
    )
    execution_adapters_require_approval: bool = Field(
        True, validation_alias=AliasChoices("EXECUTION_ADAPTERS_REQUIRE_APPROVAL")
    )

    # Central operational event inbox used by GitHub, provider deployment watchers
    # and runtime services. The ingest token is separate from the HIVE admin token.
    ops_event_ingest_enabled: bool = Field(
        False, validation_alias=AliasChoices("OPS_EVENT_INGEST_ENABLED")
    )
    ops_event_ingest_token: str = Field(
        "", validation_alias=AliasChoices("OPS_EVENT_INGEST_TOKEN")
    )
    recovery_signal_ingest_enabled: bool = Field(
        True, validation_alias=AliasChoices("RECOVERY_SIGNAL_INGEST_ENABLED")
    )
    ops_event_memory_limit: int = Field(
        200, ge=10, le=2000, validation_alias=AliasChoices("OPS_EVENT_MEMORY_LIMIT")
    )

    hive_sage_only_required: bool = Field(False, validation_alias="HIVE_SAGE_ONLY_REQUIRED")
    hive_service_health_sage_enabled: bool = Field(False, validation_alias="HIVE_SERVICE_HEALTH_SAGE_ENABLED")
    hive_service_health_sage_token: SecretStr = Field(default_factory=lambda: SecretStr(""), validation_alias="HIVE_SERVICE_HEALTH_CALLER_TOKEN")
    hive_service_policy_sage_token: SecretStr = Field(default_factory=lambda: SecretStr(""), validation_alias="HIVE_SERVICE_POLICY_CALLER_TOKEN")

    # Read-only ecosystem service monitoring for the HIVE-UI Ops dashboard.
    # Targets are operator-controlled environment values; request callers cannot
    # supply arbitrary URLs. Results are redacted, bounded and cached.
    repo_health_enabled: bool = Field(True, validation_alias=AliasChoices("REPO_HEALTH_ENABLED"))
    repo_health_timeout_seconds: float = Field(
        6.0, validation_alias=AliasChoices("REPO_HEALTH_TIMEOUT_SECONDS")
    )
    repo_health_cache_seconds: int = Field(
        30, validation_alias=AliasChoices("REPO_HEALTH_CACHE_SECONDS")
    )
    hive_ui_health_url: str = Field(
        "https://hive.jonathan-harris.online/health",
        validation_alias=AliasChoices("HIVE_UI_HEALTH_URL"),
    )
    aims_ui_health_url: str = Field(
        "https://chat.jonathan-harris.online/livez",
        validation_alias=AliasChoices("AIMS_UI_HEALTH_URL"),
    )
    aims_ui_readiness_url: str = Field(
        "https://chat.jonathan-harris.online/readyz",
        validation_alias=AliasChoices("AIMS_UI_READINESS_URL"),
    )
    aims_private_mesh: bool = Field(False, validation_alias=AliasChoices("AIMS_PRIVATE_MESH"))
    aims_health_url: str = Field(
        "https://zeroth-kara-jonathanharris-3296ed37.koyeb.app/livez", validation_alias=AliasChoices("AIMS_HEALTH_URL")
    )
    aims_operational_health_url: str = Field(
        "https://zeroth-kara-jonathanharris-3296ed37.koyeb.app/readyz",
        validation_alias=AliasChoices("AIMS_OPERATIONAL_HEALTH_URL"),
    )
    hive_sage_ops_correlation_enabled: bool = Field(False, validation_alias=AliasChoices("HIVE_SAGE_OPS_CORRELATION_ENABLED"))
    hive_work_custody_enabled: bool = Field(False, validation_alias=AliasChoices("HIVE_WORK_CUSTODY_ENABLED"))
    hive_power_custody_enabled: bool = Field(False, validation_alias=AliasChoices("HIVE_POWER_CUSTODY_ENABLED"))
    hive_work_custody_token: str = Field("", validation_alias=AliasChoices("HIVE_WORK_CUSTODY_TOKEN"))
    rams_private_mesh: bool = Field(False, validation_alias=AliasChoices("RAMS_PRIVATE_MESH"))
    rams_guarded_wake_enabled: bool = Field(False, validation_alias=AliasChoices("RAMS_GUARDED_WAKE_ENABLED"))
    rams_health_url: str = Field(
        "https://static-helaina-jonathanharris-6df5d241.koyeb.app/livez", validation_alias=AliasChoices("RAMS_HEALTH_URL")
    )
    rams_readiness_url: str = Field(
        "https://static-helaina-jonathanharris-6df5d241.koyeb.app/readiness",
        validation_alias=AliasChoices("RAMS_READINESS_URL"),
    )
    rams_health_bearer_token: str = Field(
        "", validation_alias=AliasChoices("RAMS_HEALTH_BEARER_TOKEN", "RMS_API_KEY")
    )
    rams_readiness_bearer_token: str = Field(
        "",
        validation_alias=AliasChoices(
            "RAMS_READINESS_BEARER_TOKEN", "RAMS_API_KEY", "RMS_API_KEY"
        ),
    )

    # Service origins and credentials for operational integrations.
    aims_base_url: str = Field(
        "https://zeroth-kara-jonathanharris-3296ed37.koyeb.app", validation_alias=AliasChoices("AIMS_BASE_URL")
    )
    aims_api_key: str = Field("", validation_alias=AliasChoices("AIMS_API_KEY"))
    # Ordinary interactive Chat only. No generic Tavily key or account fallback.
    hive_chat_tavily_enabled: str = Field("", validation_alias="HIVE_CHAT_TAVILY_ENABLED")
    hive_tavily_egress_enabled: bool = Field(False, validation_alias="HIVE_TAVILY_EGRESS_ENABLED")
    hive_tavily_egress_caller_token: SecretStr = Field(
        default_factory=lambda: SecretStr(""), validation_alias="HIVE_TAVILY_EGRESS_CALLER_TOKEN"
    )
    hive_chat_tavily_api_key: SecretStr = Field(
        default_factory=lambda: SecretStr(""), validation_alias="HIVE_CHAT_TAVILY_API_KEY"
    )
    hive_chat_tavily_free_no_overages_key_limit_verified: str = Field(
        "", validation_alias="HIVE_CHAT_TAVILY_FREE_NO_OVERAGES_KEY_LIMIT_VERIFIED"
    )
    hive_chat_tavily_verified_key_sha256: SecretStr = Field(
        default_factory=lambda: SecretStr(""), validation_alias="HIVE_CHAT_TAVILY_VERIFIED_KEY_SHA256"
    )
    hive_chat_tavily_release_expires_at: str = Field(
        "", validation_alias="HIVE_CHAT_TAVILY_RELEASE_EXPIRES_AT"
    )
    # Separate, opt-in owner-only Cloudflare Workers Free inference account.
    secure_cf_enabled: bool = Field(False, validation_alias="HIVE_SECURE_CF_ENABLED")
    hive_secure_cf_chat_enabled: bool = Field(False, validation_alias="HIVE_SECURE_CF_CHAT_ENABLED")
    secure_cf_free_verified: bool = Field(False, validation_alias="HIVE_SECURE_CF_FREE_VERIFIED")
    secure_cf_account_id: str = Field("", validation_alias="HIVE_SECURE_CF_ACCOUNT_ID")
    secure_cf_api_token: SecretStr = Field(
        default_factory=lambda: SecretStr(""), validation_alias="HIVE_SECURE_CF_API_TOKEN"
    )
    hive_secure_cf_sage_enabled: bool = Field(False, validation_alias="HIVE_SECURE_CF_SAGE_ENABLED")
    hive_secure_cf_sage_token: SecretStr = Field(
        default_factory=lambda: SecretStr(""), validation_alias="HIVE_SECURE_CF_SAGE_CALLER_TOKEN"
    )
    # Separately scoped, default-off operator bridge; not a provider/service route.
    redacted_analysis_enabled: bool = Field(
        False, validation_alias=AliasChoices("HIVE_REDACTED_ANALYSIS_ENABLED")
    )
    redacted_analysis_private_mesh_verified: bool = Field(
        False, validation_alias=AliasChoices("HIVE_REDACTED_ANALYSIS_PRIVATE_MESH_VERIFIED")
    )
    redacted_analysis_service_token: SecretStr = Field(
        default_factory=lambda: SecretStr(""), validation_alias=AliasChoices("HIVE_REDACTED_ANALYSIS_SERVICE_TOKEN")
    )
    redacted_analysis_paid_enabled: bool = Field(
        False, validation_alias=AliasChoices("HIVE_REDACTED_ANALYSIS_PAID_ENABLED")
    )
    redacted_analysis_paid_mesh_verified: bool = Field(
        False, validation_alias=AliasChoices("HIVE_REDACTED_ANALYSIS_PAID_MESH_VERIFIED")
    )
    redacted_analysis_paid_service_token: SecretStr = Field(
        default_factory=lambda: SecretStr(""), validation_alias=AliasChoices("HIVE_REDACTED_ANALYSIS_PAID_SERVICE_TOKEN")
    )
    rams_base_url: str = Field(
        "https://static-helaina-jonathanharris-6df5d241.koyeb.app", validation_alias=AliasChoices("RAMS_BASE_URL")
    )
    rams_api_key: str = Field(
        "", validation_alias=AliasChoices("RAMS_API_KEY", "RMS_API_KEY")
    )

    # RAMS QA-event ingestion into the Optimisation Engine. This is the
    # missing wire-up the deployment-readiness audit flagged as critical:
    # without it, RAMS QA events never reach the optimisation decision
    # ledger at all. Token is deliberately separate from both the HIVE admin
    # token and the ops-event ingest token, since RAMS is a distinct trusted
    # caller with its own credential.
    rams_qa_ingest_enabled: bool = Field(
        False, validation_alias=AliasChoices("RAMS_QA_INGEST_ENABLED")
    )
    rams_qa_ingest_token: str = Field(
        "", validation_alias=AliasChoices("RAMS_QA_INGEST_TOKEN")
    )

    mast_health_url: str = Field("", validation_alias=AliasChoices("MAST_HEALTH_URL"))
    mast_status_url: str = Field("", validation_alias=AliasChoices("MAST_STATUS_URL"))
    mast_monitor_mode: Literal["auto", "koyeb", "r2", "http", "disabled"] = Field(
        "auto", validation_alias=AliasChoices("MAST_MONITOR_MODE")
    )
    mast_state_r2_lane: str = Field(
        "meta_system", validation_alias=AliasChoices("MAST_STATE_R2_LANE")
    )
    mast_state_object_key: str = Field(
        "state/mast/scheduler-state.json",
        validation_alias=AliasChoices("MAST_STATE_OBJECT_KEY"),
    )
    mast_operator_control_object_key: str = Field(
        "state/mast/operator-control.json",
        validation_alias=AliasChoices("MAST_OPERATOR_CONTROL_OBJECT_KEY"),
    )
    mast_state_healthy_max_age_seconds: int = Field(
        90,
        ge=20,
        le=3600,
        validation_alias=AliasChoices("MAST_STATE_HEALTHY_MAX_AGE_SECONDS"),
    )
    mast_state_down_max_age_seconds: int = Field(
        300,
        ge=60,
        le=86_400,
        validation_alias=AliasChoices("MAST_STATE_DOWN_MAX_AGE_SECONDS"),
    )
    mast_state_max_bytes: int = Field(
        1_048_576,
        ge=1024,
        le=8_388_608,
        validation_alias=AliasChoices("MAST_STATE_MAX_BYTES"),
    )

    # Koyeb control-plane integration. HIVE talks to Koyeb directly for on-demand
    # AIMS/RAMS wake requests and for MAST Worker status. This avoids treating the
    # Koyeb Worker as an HTTP service or using R2 as a command bus.
    koyeb_token: str = Field("", validation_alias=AliasChoices("KOYEB_TOKEN"))
    hive_koyeb_egress_enabled: bool = Field(False, validation_alias=AliasChoices("HIVE_KOYEB_EGRESS_ENABLED"))
    hive_koyeb_read_token: SecretStr = Field(default_factory=lambda: SecretStr(""), validation_alias=AliasChoices("HIVE_KOYEB_READ_CALLER_TOKEN"))
    hive_koyeb_wake_token: SecretStr = Field(default_factory=lambda: SecretStr(""), validation_alias=AliasChoices("HIVE_KOYEB_WAKE_CALLER_TOKEN"))
    koyeb_service_id_aims: str = Field("", validation_alias=AliasChoices("KOYEB_SERVICE_ID_AIMS"))
    koyeb_service_id_rams: str = Field("", validation_alias=AliasChoices("KOYEB_SERVICE_ID_RAMS"))
    koyeb_service_id_mast: str = Field("", validation_alias=AliasChoices("KOYEB_SERVICE_ID_MAST"))
    koyeb_service_id_hive: str = Field("", validation_alias=AliasChoices("KOYEB_SERVICE_ID_HIVE"))
    mast_base_url: str = Field("", validation_alias=AliasChoices("MAST_BASE_URL"))
    mast_admin_token: str = Field(
        "", validation_alias=AliasChoices("MAST_ADMIN_TOKEN", "CRON_ADMIN_TOKEN")
    )
    service_wake_timeout_seconds: int = Field(
        150,
        ge=15,
        le=600,
        validation_alias=AliasChoices("SERVICE_WAKE_TIMEOUT_SECONDS"),
    )
    # Guarded RAMS observation is separate from MAST's 180s command admission.
    rams_guarded_wake_timeout_seconds: int = Field(
        360,
        ge=180,
        le=600,
        validation_alias=AliasChoices("RAMS_GUARDED_WAKE_TIMEOUT_SECONDS"),
    )
    service_wake_poll_interval_seconds: float = Field(
        3.0,
        ge=1.0,
        le=30.0,
        validation_alias=AliasChoices("SERVICE_WAKE_POLL_INTERVAL_SECONDS"),
    )

    irs_health_url: str = Field(
        "https://images.jonathan-harris.online/health.json",
        validation_alias=AliasChoices("IRS_HEALTH_URL"),
    )
    website_health_url: str = Field(
        "https://jonathan-harris.online/health.json",
        validation_alias=AliasChoices("WEBSITE_HEALTH_URL"),
    )

    openrouter_api_key: str = Field("", validation_alias=AliasChoices("OPENROUTER_API_KEY"))
    hive_openrouter_egress_enabled: bool = Field(False, validation_alias=AliasChoices("HIVE_OPENROUTER_EGRESS_ENABLED"))
    hive_openrouter_egress_token: SecretStr = Field(default_factory=lambda: SecretStr(""), validation_alias=AliasChoices("HIVE_OPENROUTER_EGRESS_CALLER_TOKEN"))

    # The process-wide cached Settings object shares a random cache namespace
    # across clients. Changing a credential rotates it without hashing that
    # credential or exposing it in any cache key.
    _openrouter_cache_lease: tuple[bool, SecretStr, str] | None = PrivateAttr(default=None)

    def openrouter_cache_identity(self) -> str:
        selected = self.hive_openrouter_egress_enabled
        credential = (self.hive_openrouter_egress_token if selected
                      else SecretStr(self.openrouter_api_key))
        lease = self._openrouter_cache_lease
        if lease is None or lease[0] != selected or lease[1] != credential:
            lease = (selected, credential, secrets.token_hex(32))
            self._openrouter_cache_lease = lease
        return lease[2]

    @property
    def openrouter_transport_configured(self) -> bool:
        from app.services.sage_openrouter import configured
        return configured(self)

    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_site_url: str = "https://jonathan-harris.online"
    openrouter_app_title: str = Field(
        "JH Ops Chat", validation_alias=AliasChoices("OPENROUTER_APP_TITLE", "OPENROUTER_APP_NAME")
    )

    # The Council registry is the runtime authority; these pinned IDs are
    # last-known-good fallbacks with distinct quality and cost roles.
    default_model: str = "openai/gpt-5.6-luna"
    cheap_model: str = "openai/gpt-5.6-luna"
    balanced_model: str = "openai/gpt-6.1-terra"
    premium_model: str = "openai/gpt-6.1-sol"
    code_model: str = "openai/gpt-5.6-luna"
    audit_model: str = "openai/gpt-6.1-terra"
    openrouter_model_migration_enabled: bool = True
    balanced_model_test_override: str = ""
    premium_model_test_override: str = ""
    code_model_test_override: str = ""
    audit_model_test_override: str = ""
    openrouter_scheduled_flex_enabled: bool = True
    openrouter_flex_timeout_seconds: float = Field(default=240, ge=30, le=600)

    @model_validator(mode="after")
    def configure_aims_private_mesh(self) -> "Settings":
        """Explicit native private AIMS origin only; conflicting public overrides fail closed."""
        if not self.aims_private_mesh:
            return self
        base = self.aims_base_url.strip().rstrip("/")
        if not re.fullmatch(r"http://aims\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.internal:3000", base):
            raise ValueError("AIMS_PRIVATE_MESH requires provisioned AIMS internal origin on port 3000")
        if "aims_health_url" in self.model_fields_set and self.aims_health_url.strip() != base + "/livez":
            raise ValueError("AIMS_PRIVATE_MESH conflicts with explicit AIMS_HEALTH_URL")
        if "aims_operational_health_url" in self.model_fields_set:
            operational = self.aims_operational_health_url.strip()
            if operational not in (base + "/readyz", base + "/ops/health"):
                raise ValueError("AIMS_PRIVATE_MESH conflicts with explicit AIMS_OPERATIONAL_HEALTH_URL")
        else:
            operational = base + "/readyz"
        self.aims_base_url = base
        self.aims_health_url = base + "/livez"
        self.aims_operational_health_url = operational
        return self

    @model_validator(mode="after")
    def configure_rams_private_mesh(self) -> "Settings":
        """Explicitly select one native Koyeb RAMS origin without public fallback."""
        production = not self.is_dev
        base = self.rams_base_url.strip().rstrip("/")
        if not self.rams_private_mesh:
            if self.rams_guarded_wake_enabled:
                raise ValueError("RAMS_GUARDED_WAKE_ENABLED requires RAMS_PRIVATE_MESH")
            if production:
                rollback = "https://static-helaina-jonathanharris-6df5d241.koyeb.app"
                if not {"rams_private_mesh", "rams_base_url"} <= self.model_fields_set or base != rollback:
                    raise ValueError("Production RAMS requires explicit private selection or exact authorised rollback")
                for field, path in (("rams_health_url", "/livez"), ("rams_readiness_url", "/readiness")):
                    if getattr(self, field).strip() != rollback + path:
                        raise ValueError(f"Production RAMS rollback conflicts with {field.upper()}")
            return self
        if production and base != "http://rams.static-helaina.internal:8000":
            raise ValueError("Production RAMS_PRIVATE_MESH requires the exact provisioned private origin")
        if not re.fullmatch(r"http://rams\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.internal:8000", base):
            raise ValueError("RAMS_PRIVATE_MESH requires provisioned RAMS internal origin on port 8000")
        for field, path in (("rams_health_url", "/livez"), ("rams_readiness_url", "/readiness")):
            expected = base + path
            if field in self.model_fields_set and getattr(self, field).strip() != expected:
                raise ValueError(f"RAMS_PRIVATE_MESH conflicts with explicit {field.upper()}")
            setattr(self, field, expected)
        self.rams_base_url = base
        return self

    @model_validator(mode="after")
    def apply_model_migration(self) -> "Settings":
        """Migrate stale deployment values; explicit per-role overrides win."""
        replacements = {
            "balanced_model": ("anthropic/claude-sonnet-5.5", "openai/gpt-6.1-terra"),
            "audit_model": ("anthropic/claude-sonnet-5.5", "openai/gpt-6.1-terra"),
            "premium_model": ("anthropic/claude-opus-5.5", "openai/gpt-6.1-sol"),
            "code_model": ("openai/gpt-5.6-sol", "openai/gpt-5.6-luna"),
        }
        for field, (baseline, candidate) in replacements.items():
            override = getattr(self, f"{field}_test_override").strip()
            if override:
                setattr(self, field, override)
            elif self.openrouter_model_migration_enabled and getattr(self, field) == baseline:
                setattr(self, field, candidate)
        return self

    openrouter_free_fallback_model: str = "nvidia/nemotron-3-ultra-550b-a55b:free"
    allow_paid_fallback: bool = False
    # Free OpenRouter endpoints may retain prompts for provider improvement and
    # are therefore public-data-only by default. This is a data-governance
    # control, not a spending control.
    openrouter_free_fallback_public_only: bool = Field(
        True,
        validation_alias=AliasChoices("OPENROUTER_FREE_FALLBACK_PUBLIC_ONLY"),
    )
    openrouter_model_preflight_enabled: bool = True
    openrouter_model_list_timeout_seconds: float = 10
    openrouter_attempt_timeout_seconds: float = Field(
        30,
        validation_alias=AliasChoices(
            "OPENROUTER_ATTEMPT_TIMEOUT_SECONDS", "OPENROUTER_REQUEST_TIMEOUT_SECONDS"
        ),
    )
    openrouter_stream_idle_timeout_seconds: float = Field(
        18, validation_alias=AliasChoices("OPENROUTER_STREAM_IDLE_TIMEOUT_SECONDS")
    )
    openrouter_stream_first_token_timeout_seconds: float = Field(
        12, validation_alias=AliasChoices("OPENROUTER_STREAM_FIRST_TOKEN_TIMEOUT_SECONDS")
    )
    openrouter_max_fallback_attempts: int = 2
    openrouter_empty_reply_retry_enabled: bool = True
    openrouter_min_response_tokens: int = 80

    # Headroom inline context optimisation. HIVE uses the library directly
    # instead of a second proxy process, preserving the existing Koyeb topology.
    # The latest conversational message and system instructions are protected by
    # default; the optional Kompress ML model stays disabled unless deliberately
    # enabled after resource testing.
    headroom_enabled: bool = Field(True, validation_alias=AliasChoices("HEADROOM_ENABLED"))
    headroom_target_ratio: float = Field(
        0.7, ge=0.5, le=0.95, validation_alias=AliasChoices("HEADROOM_TARGET_RATIO")
    )
    headroom_min_tokens_to_compress: int = Field(
        250, ge=64, le=4096, validation_alias=AliasChoices("HEADROOM_MIN_TOKENS_TO_COMPRESS")
    )
    headroom_max_input_chars: int = Field(
        262_144,
        ge=16_384,
        le=1_048_576,
        validation_alias=AliasChoices("HEADROOM_MAX_INPUT_CHARS"),
    )
    headroom_protect_recent: int = Field(
        1, ge=0, le=20, validation_alias=AliasChoices("HEADROOM_PROTECT_RECENT")
    )
    headroom_kompress_model: str = Field(
        "disabled", validation_alias=AliasChoices("HEADROOM_KOMPRESS_MODEL")
    )
    headroom_log_savings: bool = Field(
        True, validation_alias=AliasChoices("HEADROOM_LOG_SAVINGS")
    )

    # Context resilience. General HIVE work prefers Context Gateway; coding
    # tasks prefer LeanCTX. Empty proxy URLs make that route a zero-cost skip,
    # so HIVE remains operational before/while the side services are deployed.
    context_primary_provider: Literal[
        "leanctx", "context_gateway", "headroom", "openrouter", "deterministic", "direct"
    ] = Field(
        "context_gateway", validation_alias=AliasChoices("HIVE_CONTEXT_PRIMARY_PROVIDER")
    )
    context_coding_primary_provider: Literal[
        "leanctx", "context_gateway", "headroom", "openrouter", "deterministic", "direct"
    ] = Field(
        "leanctx", validation_alias=AliasChoices("HIVE_CONTEXT_CODING_PRIMARY_PROVIDER")
    )
    context_fallback_providers: str = Field(
        "headroom,openrouter,deterministic,direct",
        validation_alias=AliasChoices("HIVE_CONTEXT_FALLBACK_PROVIDERS"),
    )
    context_coding_fallback_providers: str = Field(
        "context_gateway,headroom,openrouter,deterministic,direct",
        validation_alias=AliasChoices("HIVE_CONTEXT_CODING_FALLBACK_PROVIDERS"),
    )
    leanctx_base_url: str = Field(
        "", validation_alias=AliasChoices("HIVE_LEANCTX_BASE_URL")
    )
    leanctx_api_key: str = Field(
        "", validation_alias=AliasChoices("HIVE_LEANCTX_API_KEY", "LEAN_CTX_PROXY_TOKEN")
    )
    context_gateway_base_url: str = Field(
        "", validation_alias=AliasChoices("HIVE_CONTEXT_GATEWAY_BASE_URL")
    )
    context_gateway_api_key: str = Field(
        "", validation_alias=AliasChoices("HIVE_CONTEXT_GATEWAY_API_KEY")
    )
    context_local_max_chars: int = Field(
        120_000, ge=8_192, le=1_048_576, validation_alias=AliasChoices("HIVE_CONTEXT_LOCAL_MAX_CHARS")
    )

    chat_with_file_model_timeout_seconds: float = 30

    cf_r2_account_id: str = Field(
        "", validation_alias=AliasChoices("CF_R2_ACCOUNT_ID", "R2_ACCOUNT_ID")
    )
    cf_r2_access_key_id: str = Field(
        "", validation_alias=AliasChoices("CF_R2_ACCESS_KEY_ID", "R2_ACCESS_KEY_ID")
    )
    cf_r2_secret_access_key: str = Field(
        "", validation_alias=AliasChoices("CF_R2_SECRET_ACCESS_KEY", "R2_SECRET_ACCESS_KEY")
    )
    cf_r2_bucket: str = Field(
        "ops-chat-uploads",
        validation_alias=AliasChoices("CF_R2_BUCKET", "R2_BUCKET_UPLOADS", "R2_BUCKET"),
    )
    cf_r2_public_base_url: str = Field(
        "", validation_alias=AliasChoices("CF_R2_PUBLIC_BASE_URL", "R2_PUBLIC_BASE_URL")
    )
    cf_r2_endpoint_url: str = Field(
        "", validation_alias=AliasChoices("CF_R2_ENDPOINT_URL", "R2_ENDPOINT_URL")
    )
    r2_region: str = Field("auto", validation_alias=AliasChoices("R2_REGION", "AWS_REGION"))
    r2_connect_timeout_seconds: int = 8
    r2_read_timeout_seconds: int = 20
    r2_max_attempts: int = 2
    r2_addressing_style: str = "path"
    hive_r2_egress_enabled: bool = Field(False, validation_alias=AliasChoices("HIVE_R2_EGRESS_ENABLED"))
    hive_r2_egress_read_token: SecretStr = Field(default_factory=lambda: SecretStr(""), validation_alias=AliasChoices("HIVE_R2_EGRESS_READ_CALLER_TOKEN"))
    hive_r2_egress_write_token: SecretStr = Field(default_factory=lambda: SecretStr(""), validation_alias=AliasChoices("HIVE_R2_EGRESS_WRITE_CALLER_TOKEN"))
    r2_multi_bucket_read_enabled: bool = Field(
        False, validation_alias=AliasChoices("R2_MULTI_BUCKET_READ_ENABLED")
    )
    r2_multi_bucket_write_enabled: bool = Field(
        True, validation_alias=AliasChoices("R2_MULTI_BUCKET_WRITE_ENABLED")
    )
    r2_read_access_key_id: str = Field("", validation_alias=AliasChoices("R2_READ_ACCESS_KEY_ID"))
    r2_read_secret_access_key: str = Field(
        "", validation_alias=AliasChoices("R2_READ_SECRET_ACCESS_KEY")
    )
    r2_multi_bucket_max_scan_keys: int = Field(
        5000, validation_alias=AliasChoices("R2_MULTI_BUCKET_MAX_SCAN_KEYS")
    )
    r2_download_max_bytes: int = Field(
        512 * 1024 * 1024, validation_alias=AliasChoices("R2_DOWNLOAD_MAX_BYTES")
    )
    r2_required_read_lanes: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        validation_alias=AliasChoices("R2_REQUIRED_READ_LANES"),
    )

    # v1.6 ecosystem R2 lane registry. Only operational/evidence lanes that
    # HIVE actively needs are registered. Static delivery buckets such as
    # brand-assets, podcastart and blog-images deliberately stay outside HIVE.
    r2_bucket_audits: str = Field("audits", validation_alias=AliasChoices("R2_BUCKET_AUDITS"))
    r2_bucket_blog: str = Field("", validation_alias=AliasChoices("R2_BUCKET_BLOG"))
    r2_bucket_blog_rss: str = Field("", validation_alias=AliasChoices("R2_BUCKET_BLOG_RSS"))
    r2_bucket_meta_system: str = Field("", validation_alias=AliasChoices("R2_BUCKET_META_SYSTEM"))
    r2_bucket_podcast: str = Field("", validation_alias=AliasChoices("R2_BUCKET_PODCAST"))
    r2_bucket_podcast_rss_feeds: str = Field(
        "", validation_alias=AliasChoices("R2_BUCKET_PODCAST_RSS_FEEDS")
    )
    r2_bucket_rss_feeds: str = Field("", validation_alias=AliasChoices("R2_BUCKET_RSS_FEEDS"))
    r2_bucket_transcripts: str = Field("", validation_alias=AliasChoices("R2_BUCKET_TRANSCRIPTS"))
    r2_bucket_repositories: str = Field(
        "hive-repositories", validation_alias=AliasChoices("R2_BUCKET_REPOSITORIES")
    )
    r2_public_base_url_repositories: str = Field(
        "",
        validation_alias=AliasChoices("R2_PUBLIC_BASE_URL_REPOSITORIES"),
    )
    r2_public_base_url_audits: str = Field(
        "", validation_alias=AliasChoices("R2_PUBLIC_BASE_URL_AUDITS")
    )
    r2_public_base_url_blog: str = Field(
        "", validation_alias=AliasChoices("R2_PUBLIC_BASE_URL_BLOG")
    )
    r2_public_base_url_blog_rss: str = Field(
        "", validation_alias=AliasChoices("R2_PUBLIC_BASE_URL_BLOG_RSS")
    )
    r2_public_base_url_meta_system: str = Field(
        "", validation_alias=AliasChoices("R2_PUBLIC_BASE_URL_META_SYSTEM")
    )
    r2_public_base_url_podcast: str = Field(
        "", validation_alias=AliasChoices("R2_PUBLIC_BASE_URL_PODCAST")
    )
    r2_public_base_url_podcast_rss: str = Field(
        "", validation_alias=AliasChoices("R2_PUBLIC_BASE_URL_PODCAST_RSS")
    )
    r2_public_base_url_rss: str = Field("", validation_alias=AliasChoices("R2_PUBLIC_BASE_URL_RSS"))
    r2_public_base_url_transcript: str = Field(
        "", validation_alias=AliasChoices("R2_PUBLIC_BASE_URL_TRANSCRIPT")
    )
    # Phase 1 - Repository Intelligence. Uploaded repository ZIPs are extracted
    # into a per-process temp root and are never persisted permanently on
    # local disk. repository_ttl_seconds is the expiry threshold used when
    # cleanup is invoked manually or by an external scheduler.
    repository_manager_enabled: bool = Field(
        True, validation_alias=AliasChoices("REPOSITORY_MANAGER_ENABLED")
    )
    repository_temp_dir: str = Field(
        "", validation_alias=AliasChoices("REPOSITORY_TEMP_DIR")
    )
    repository_ttl_seconds: int = Field(
        6 * 3600, validation_alias=AliasChoices("REPOSITORY_TTL_SECONDS")
    )
    repository_max_files: int = Field(
        20_000, validation_alias=AliasChoices("REPOSITORY_MAX_FILES")
    )
    repository_max_uncompressed_bytes: int = Field(
        512 * 1024 * 1024, validation_alias=AliasChoices("REPOSITORY_MAX_UNCOMPRESSED_BYTES")
    )
    repository_bulk_max_count: int = Field(
        8, ge=1, le=32, validation_alias=AliasChoices("REPOSITORY_BULK_MAX_COUNT")
    )
    repository_bulk_max_total_bytes: int = Field(
        800 * 1024 * 1024,
        ge=1,
        validation_alias=AliasChoices("REPOSITORY_BULK_MAX_TOTAL_BYTES"),
    )
    repository_bulk_concurrency: int = Field(
        2, ge=1, le=8, validation_alias=AliasChoices("REPOSITORY_BULK_CONCURRENCY")
    )

    # Repository improvement orchestration. Model self-improvement/council
    # attempts are distinct from operator-selected repository work passes.
    # exhausted before expert council review, with strict cost/run ceilings.
    repository_improvement_max_loops: int = Field(
        4, ge=1, le=4, validation_alias=AliasChoices("REPOSITORY_IMPROVEMENT_MAX_LOOPS")
    )
    repository_improvement_max_council_runs: int = Field(
        2, ge=0, le=2, validation_alias=AliasChoices("REPOSITORY_IMPROVEMENT_MAX_COUNCIL_RUNS")
    )
    repository_improvement_success_threshold: float = Field(
        0.95, ge=0.0, le=1.0, validation_alias=AliasChoices("REPOSITORY_IMPROVEMENT_SUCCESS_THRESHOLD")
    )
    repository_improvement_near_threshold_tolerance: float = Field(
        0.05, ge=0.0, le=0.10,
        validation_alias=AliasChoices("REPOSITORY_IMPROVEMENT_NEAR_THRESHOLD_TOLERANCE"),
    )
    repository_improvement_max_change_ratio: float = Field(
        0.12, ge=0.01, le=0.50,
        validation_alias=AliasChoices("REPOSITORY_IMPROVEMENT_MAX_CHANGE_RATIO"),
    )
    repository_improvement_max_change_files: int = Field(
        100, ge=1, le=500,
        validation_alias=AliasChoices("REPOSITORY_IMPROVEMENT_MAX_CHANGE_FILES"),
    )
    repository_improvement_max_work_passes: int = Field(
        8, ge=1, le=8,
        validation_alias=AliasChoices("REPOSITORY_IMPROVEMENT_MAX_WORK_PASSES"),
    )

    # Optional SQL persistence. Operational rows can use local SQLite,
    # PostgreSQL, or Cloudflare D1 through the REST API.
    database_enabled: bool = Field(False, validation_alias=AliasChoices("DATABASE_ENABLED"))
    database_auto_init: bool = Field(True, validation_alias=AliasChoices("DATABASE_AUTO_INIT"))
    database_backend: Literal["auto", "postgres", "sqlite", "d1"] = Field(
        "auto", validation_alias=AliasChoices("DATABASE_BACKEND")
    )
    database_d1_database_id: str = Field(
        "", validation_alias=AliasChoices("DATABASE_D1_DATABASE_ID", "D1_SQL_DATABASE_ID")
    )
    database_url: str = Field("", validation_alias=AliasChoices("DATABASE_URL", "DATABASE_URI"))
    database_host: str = Field("", validation_alias=AliasChoices("DATABASE_HOST", "POSTGRES_HOST"))
    database_port: int = Field(
        5432, validation_alias=AliasChoices("DATABASE_PORT", "POSTGRES_PORT")
    )
    database_user: str = Field("", validation_alias=AliasChoices("DATABASE_USER", "POSTGRES_USER"))
    database_password: str = Field(
        "", validation_alias=AliasChoices("DATABASE_PASSWORD", "POSTGRES_PASSWORD")
    )
    database_name: str = Field(
        "", validation_alias=AliasChoices("DATABASE_NAME", "POSTGRES_DB", "POSTGRES_DATABASE")
    )
    database_sslmode: str = "require"
    database_connect_timeout_seconds: int = Field(
        8, validation_alias=AliasChoices("DATABASE_CONNECT_TIMEOUT_SECONDS")
    )
    database_statement_timeout_seconds: int = Field(
        30, validation_alias=AliasChoices("DATABASE_STATEMENT_TIMEOUT_SECONDS")
    )

    # Optional Cloudflare D1 metadata store. D1 is kept separate from the SQL
    # conversation store so it can be used for ecosystem indexes/cache snapshots.
    d1_enabled: bool = Field(False, validation_alias=AliasChoices("D1_ENABLED"))
    hive_d1_egress_enabled: bool = Field(False, validation_alias=AliasChoices("HIVE_D1_EGRESS_ENABLED"))
    hive_d1_egress_token: SecretStr = Field(default_factory=lambda: SecretStr(""), validation_alias=AliasChoices("HIVE_D1_EGRESS_CALLER_TOKEN"))

    @property
    def d1_transport_configured(self) -> bool:
        if self.hive_d1_egress_enabled:
            from app.storage.sage_d1 import configured
            return configured(self)
        return bool(self.d1_account_id and self.d1_api_key)

    d1_auto_init: bool = Field(False, validation_alias=AliasChoices("D1_AUTO_INIT"))
    d1_account_id: str = Field(
        "", validation_alias=AliasChoices("D1_ACCOUNT_ID", "CF_ACCOUNT_ID", "R2_ACCOUNT_ID")
    )
    d1_api_key: str = Field(
        "",
        validation_alias=AliasChoices(
            "D1_API_KEY", "D1_api_key", "D1_API_TOKEN", "CF_D1_API_TOKEN"
        ),
    )
    d1_database_id: str = Field("", validation_alias=AliasChoices("D1_DATABASE_ID", "D1_UUID"))
    recovery_d1_database_id: str = Field(
        "bf78bd7a-e224-465a-a04e-443822204980",
        validation_alias=AliasChoices("RECOVERY_D1_DATABASE_ID"),
    )
    sage_recovery_d1_database_id: str = Field(
        "", validation_alias=AliasChoices("SAGE_RECOVERY_D1_DATABASE_ID"),
    )
    d1_database_name: str = Field(
        "database-hive", validation_alias=AliasChoices("D1_DATABASE_NAME", "D1_DATABASE")
    )
    d1_reset_database_names: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["database-hive", "database-comms-hub"],
        validation_alias=AliasChoices("D1_RESET_DATABASE_NAMES"),
    )
    d1_timeout_seconds: int = Field(3, validation_alias=AliasChoices("D1_TIMEOUT_SECONDS"))
    d1_max_attempts: int = Field(1, validation_alias=AliasChoices("D1_MAX_ATTEMPTS"))

    # Optional Cloudflare Vectorize semantic retrieval. SQL chunks remain the
    # source of truth; Vectorize only stores/searches embeddings keyed by SQL chunk IDs.
    vectorize_enabled: bool = Field(False, validation_alias=AliasChoices("VECTORIZE_ENABLED"))
    vectorize_account_id: str = Field(
        "",
        validation_alias=AliasChoices(
            "VECTORIZE_ACCOUNT_ID", "CF_VECTORIZE_ACCOUNT_ID", "CF_ACCOUNT_ID", "R2_ACCOUNT_ID"
        ),
    )
    vectorize_api_token: str = Field(
        "",
        validation_alias=AliasChoices(
            "VECTORIZE_API_TOKEN", "Vectorize_API_kEY", "CF_VECTORIZE_API_TOKEN", "CF_API_TOKEN"
        ),
    )
    vectorize_index_name: str = Field(
        "hive-chunks", validation_alias=AliasChoices("VECTORIZE_INDEX_NAME", "CF_VECTORIZE_INDEX")
    )
    vectorize_timeout_seconds: int = Field(
        15, validation_alias=AliasChoices("VECTORIZE_TIMEOUT_SECONDS")
    )
    vectorize_max_attempts: int = Field(2, validation_alias=AliasChoices("VECTORIZE_MAX_ATTEMPTS"))
    vectorize_top_k: int = Field(8, validation_alias=AliasChoices("VECTORIZE_TOP_K"))
    vectorize_return_metadata: str | bool = Field(
        "all", validation_alias=AliasChoices("VECTORIZE_RETURN_METADATA")
    )

    hive_embeddings_egress_enabled: bool = Field(False, validation_alias=AliasChoices("HIVE_EMBEDDINGS_EGRESS_ENABLED"))
    hive_embeddings_egress_token: SecretStr = Field(default_factory=lambda: SecretStr(""), validation_alias=AliasChoices("HIVE_EMBEDDINGS_EGRESS_CALLER_TOKEN"))
    hive_vectorize_egress_enabled: bool = Field(False, validation_alias=AliasChoices("HIVE_VECTORIZE_EGRESS_ENABLED"))
    hive_vectorize_read_egress_token: SecretStr = Field(default_factory=lambda: SecretStr(""), validation_alias=AliasChoices("HIVE_VECTORIZE_READ_EGRESS_CALLER_TOKEN"))
    hive_vectorize_write_egress_enabled: bool = Field(False, validation_alias=AliasChoices("HIVE_VECTORIZE_WRITE_EGRESS_ENABLED"))
    hive_vectorize_write_egress_token: SecretStr = Field(default_factory=lambda: SecretStr(""), validation_alias=AliasChoices("HIVE_VECTORIZE_WRITE_EGRESS_CALLER_TOKEN"))
    hive_ai_search_egress_enabled: bool = Field(False, validation_alias=AliasChoices("HIVE_AI_SEARCH_EGRESS_ENABLED"))
    hive_ai_search_read_egress_token: SecretStr = Field(default_factory=lambda: SecretStr(""), validation_alias=AliasChoices("HIVE_AI_SEARCH_READ_EGRESS_CALLER_TOKEN"))
    hive_ai_search_edit_egress_enabled: bool = Field(False, validation_alias=AliasChoices("HIVE_AI_SEARCH_EDIT_EGRESS_ENABLED"))
    hive_ai_search_edit_egress_token: SecretStr = Field(default_factory=lambda: SecretStr(""), validation_alias=AliasChoices("HIVE_AI_SEARCH_EDIT_EGRESS_CALLER_TOKEN"))

    embeddings_enabled: bool = Field(False, validation_alias=AliasChoices("EMBEDDINGS_ENABLED"))
    embeddings_provider: str = Field(
        "cloudflare", validation_alias=AliasChoices("EMBEDDINGS_PROVIDER")
    )
    embeddings_account_id: str = Field(
        "",
        validation_alias=AliasChoices(
            "EMBEDDINGS_ACCOUNT_ID", "VECTORIZE_ACCOUNT_ID", "CF_ACCOUNT_ID", "R2_ACCOUNT_ID"
        ),
    )
    embeddings_api_token: str = Field(
        "",
        validation_alias=AliasChoices(
            "EMBEDDINGS_API_TOKEN", "VECTORIZE_API_TOKEN", "Vectorize_API_kEY", "CF_API_TOKEN"
        ),
    )
    embeddings_model: str = Field(
        "@cf/baai/bge-base-en-v1.5",
        validation_alias=AliasChoices("EMBEDDINGS_MODEL", "CF_EMBEDDING_MODEL"),
    )
    embeddings_dimensions: int = Field(768, validation_alias=AliasChoices("EMBEDDINGS_DIMENSIONS"))
    embeddings_timeout_seconds: int = Field(
        20, validation_alias=AliasChoices("EMBEDDINGS_TIMEOUT_SECONDS")
    )
    embeddings_max_batch_size: int = Field(
        32, validation_alias=AliasChoices("EMBEDDINGS_MAX_BATCH_SIZE")
    )

    # Phase 2 - Repository Memory. Cloudflare AI Search lets Repository Memory
    # be queried semantically without loading a repository's full working
    # copy. Kept as its own adapter (distinct from Vectorize) since AI Search
    # indexes are managed per named instance rather than per-chunk-id.
    ai_search_enabled: bool = Field(False, validation_alias=AliasChoices("AI_SEARCH_ENABLED"))
    ai_search_account_id: str = Field(
        "",
        validation_alias=AliasChoices(
            "AI_SEARCH_ACCOUNT_ID", "CF_ACCOUNT_ID", "VECTORIZE_ACCOUNT_ID", "R2_ACCOUNT_ID"
        ),
    )
    ai_search_api_token: str = Field(
        "", validation_alias=AliasChoices("CF_WORKERS_AI_API", "AI_SEARCH_API_TOKEN")
    )
    ai_search_instance: str = Field(
        "hive-repositories", validation_alias=AliasChoices("AI_SEARCH_INSTANCE")
    )
    # Production can manage the primary R2-backed AI Search source filter on
    # startup. This keeps repository ZIP snapshots in the same bucket while
    # limiting Cloudflare indexing to the JSON manifests prefix.
    ai_search_manage_source_filter: bool = Field(
        False, validation_alias=AliasChoices("AI_SEARCH_MANAGE_SOURCE_FILTER")
    )
    ai_search_r2_prefix: str = Field(
        "manifests/", validation_alias=AliasChoices("AI_SEARCH_R2_PREFIX")
    )
    # Static-media sources are intentionally outside HIVE knowledge retrieval.
    # Keep the policy configurable for deployments whose Cloudflare AI Search
    # instance names or source-bucket metadata differ from the defaults.
    ai_search_excluded_sources: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["brand-assets", "podcastart", "blog-images"],
        validation_alias=AliasChoices("AI_SEARCH_EXCLUDED_SOURCES"),
    )
    ai_search_timeout_seconds: int = Field(
        15, validation_alias=AliasChoices("AI_SEARCH_TIMEOUT_SECONDS")
    )
    ai_search_max_attempts: int = Field(2, validation_alias=AliasChoices("AI_SEARCH_MAX_ATTEMPTS"))
    ai_search_top_k: int = Field(8, validation_alias=AliasChoices("AI_SEARCH_TOP_K"))

    # Phase 3 - Model Registry. Optional JSON seed plus an externally durable,
    # private R2 operation log for mutations that could not reach D1.
    model_registry_seed_json: str = Field(
        "", validation_alias=AliasChoices("MODEL_REGISTRY_SEED_JSON")
    )
    model_registry_pending_r2_lane: str = Field(
        "meta_system",
        validation_alias=AliasChoices("MODEL_REGISTRY_PENDING_R2_LANE"),
    )
    model_registry_pending_r2_prefix: str = Field(
        "state/hive/model-registry-pending",
        validation_alias=AliasChoices("MODEL_REGISTRY_PENDING_R2_PREFIX"),
    )
    model_registry_pending_max_bytes: int = Field(
        1024 * 1024,
        ge=4096,
        le=16 * 1024 * 1024,
        validation_alias=AliasChoices("MODEL_REGISTRY_PENDING_MAX_BYTES"),
    )
    model_registry_pending_max_operations: int = Field(
        5000,
        ge=1,
        le=50_000,
        validation_alias=AliasChoices("MODEL_REGISTRY_PENDING_MAX_OPERATIONS"),
    )
    model_registry_pending_lease_seconds: int = Field(
        120,
        ge=15,
        le=900,
        validation_alias=AliasChoices("MODEL_REGISTRY_PENDING_LEASE_SECONDS"),
    )

    # Phase 4 - Provider Framework. OpenRouter is always discovered when
    # openrouter_api_key is configured. Additional OpenRouter-compatible
    # providers (same /models shape) can be added purely via this JSON list,
    # e.g. '[{"name": "example", "base_url": "https://example.ai/api/v1",
    # "api_token": "..."}]', without any new provider code.
    provider_framework_extra_providers_json: str = Field(
        "", validation_alias=AliasChoices("PROVIDER_FRAMEWORK_EXTRA_PROVIDERS_JSON")
    )

    # Phase 6 - Benchmark Engine. Optional override of the default per-metric
    # weighting (coding/reasoning benchmarks, cost, latency, reliability,
    # long-context, JSON reliability, structured output, community maturity,
    # internal historical performance). Leave empty to use built-in defaults.
    benchmark_weights_json: str = Field(
        "", validation_alias=AliasChoices("BENCHMARK_WEIGHTS_JSON")
    )

    # Models below this quality score remain retained in the registry for
    # history/audit purposes, but are not exposed as selectable defaults in
    # HIVE-UI. This is an advisory catalogue visibility filter.
    model_registry_min_visible_score: float = Field(
        0.72,
        ge=0.0,
        le=1.0,
        validation_alias=AliasChoices("MODEL_REGISTRY_MIN_VISIBLE_SCORE"),
    )
    # Operator-selected expert models require time-bounded evidence. Missing
    # evidence sends the request to its governed baseline; the workload is not
    # rejected. Cost thresholds remain advisory and never block execution.
    model_governance_enabled: bool = Field(
        True, validation_alias=AliasChoices("MODEL_GOVERNANCE_ENABLED")
    )
    model_governance_premium_patterns: str = Field(
        "claude-opus,gpt-4,gpt-5.3-codex",
        validation_alias=AliasChoices("MODEL_GOVERNANCE_PREMIUM_PATTERNS"),
    )
    model_governance_approval_max_days: int = Field(
        90,
        ge=1,
        le=90,
        validation_alias=AliasChoices("MODEL_GOVERNANCE_APPROVAL_MAX_DAYS"),
    )
    model_retirement_watch_days: int = Field(
        60, ge=1, le=365, validation_alias=AliasChoices("MODEL_RETIREMENT_WATCH_DAYS")
    )
    model_retirement_deprecating_days: int = Field(
        30,
        ge=1,
        le=180,
        validation_alias=AliasChoices("MODEL_RETIREMENT_DEPRECATING_DAYS"),
    )
    model_retirement_quarantine_days: int = Field(
        7,
        ge=1,
        le=90,
        validation_alias=AliasChoices("MODEL_RETIREMENT_QUARANTINE_DAYS"),
    )

    # Phase 10 - Connector Framework. GitHub is one of the four initial
    # connectors (OpenRouter, Cloudflare R2, Cloudflare AI Search, GitHub).
    github_token: str = Field("", validation_alias=AliasChoices("GITHUB_TOKEN"))
    # Separately scoped connector-status egress. Other GitHub operations retain
    # their existing paths until their own exact contracts are accepted.
    hive_github_archive_egress_enabled: bool = Field(False, validation_alias=AliasChoices("HIVE_GITHUB_ARCHIVE_EGRESS_ENABLED"))
    hive_github_archive_egress_token: SecretStr = Field(default_factory=lambda: SecretStr(""), validation_alias=AliasChoices("HIVE_GITHUB_ARCHIVE_EGRESS_CALLER_TOKEN"))
    hive_github_read_egress_enabled: bool = Field(False, validation_alias=AliasChoices("HIVE_GITHUB_READ_EGRESS_ENABLED"))
    hive_github_read_egress_token: SecretStr = Field(default_factory=lambda: SecretStr(""), validation_alias=AliasChoices("HIVE_GITHUB_READ_EGRESS_CALLER_TOKEN"))
    hive_github_egress_enabled: bool = Field(
        False, validation_alias=AliasChoices("HIVE_GITHUB_EGRESS_ENABLED")
    )
    hive_github_egress_caller_token: SecretStr = Field(
        default_factory=lambda: SecretStr(""), validation_alias=AliasChoices("HIVE_GITHUB_EGRESS_CALLER_TOKEN")
    )
    # Owner identity used by the high-risk GitHub PR approval service. The
    # interactive owner token is supplied per request by the authenticated UI
    # gateway and is never persisted by the backend.
    hive_github_owner_sage_enabled: bool = Field(False, validation_alias=AliasChoices("HIVE_GITHUB_OWNER_SAGE_ENABLED"))
    github_owner_login: str = Field("", validation_alias=AliasChoices("GITHUB_OWNER_LOGIN"))
    github_risk_approvals_enabled: bool = Field(
        False, validation_alias=AliasChoices("GITHUB_RISK_APPROVALS_ENABLED")
    )
    github_risk_approvals_governed_writes_enabled: bool = Field(
        False, validation_alias=AliasChoices("GITHUB_RISK_APPROVALS_GOVERNED_WRITES_ENABLED")
    )
    github_risk_approvals_pilot_target: str = Field(
        "", validation_alias=AliasChoices("GITHUB_RISK_APPROVALS_PILOT_TARGET")
    )
    github_repository: str = Field(
        "", validation_alias=AliasChoices("GITHUB_REPOSITORY")
    )
    # MAST schedules the full governed refresh independently of audit success.
    # HIVE downloads GitHub snapshots and runs the Repository Intelligence
    # pipeline. A separate daily bootstrap only restores missing snapshots.
    repository_github_refresh_enabled: bool = Field(
        False, validation_alias=AliasChoices("REPOSITORY_GITHUB_REFRESH_ENABLED")
    )
    repository_github_sources_json: str = Field(
        DEFAULT_GITHUB_SOURCES_JSON,
        validation_alias=AliasChoices("REPOSITORY_GITHUB_SOURCES_JSON"),
    )
    repository_github_branch: str = Field(
        "main", validation_alias=AliasChoices("REPOSITORY_GITHUB_BRANCH")
    )
    repository_github_download_timeout_seconds: float = Field(
        90.0,
        ge=5.0,
        le=600.0,
        validation_alias=AliasChoices("REPOSITORY_GITHUB_DOWNLOAD_TIMEOUT_SECONDS"),
    )

    # Backwards-compatible aliases for older adapter references.
    @property
    def cf_account_id(self) -> str:
        return self.vectorize_account_id

    @property
    def cf_api_token(self) -> str:
        return self.vectorize_api_token

    @property
    def cf_vectorize_index(self) -> str:
        return self.vectorize_index_name

    @property
    def cf_embedding_model(self) -> str:
        return self.embeddings_model

    hive_free_tier_mode: bool = Field(
        True, validation_alias=AliasChoices("HIVE_FREE_TIER_MODE", "KOYEB_FREE_TIER_MODE")
    )
    max_upload_bytes: int = Field(
        100 * 1024 * 1024, validation_alias=AliasChoices("MAX_UPLOAD_BYTES")
    )
    max_zip_files: int = Field(5000, validation_alias=AliasChoices("MAX_ZIP_FILES"))
    max_zip_uncompressed_bytes: int = Field(
        500 * 1024 * 1024, validation_alias=AliasChoices("MAX_ZIP_UNCOMPRESSED_BYTES")
    )
    max_file_read_bytes: int = Field(
        2 * 1024 * 1024, validation_alias=AliasChoices("MAX_FILE_READ_BYTES")
    )
    max_file_chat_chars: int = Field(24_000, validation_alias=AliasChoices("MAX_FILE_CHAT_CHARS"))
    file_chunk_max_chars: int = Field(4000, validation_alias=AliasChoices("FILE_CHUNK_MAX_CHARS"))
    file_chunk_overlap_chars: int = Field(
        400, validation_alias=AliasChoices("FILE_CHUNK_OVERLAP_CHARS")
    )
    file_chunk_max_count: int = Field(500, validation_alias=AliasChoices("FILE_CHUNK_MAX_COUNT"))
    file_retrieval_max_chunks: int = Field(
        6, validation_alias=AliasChoices("FILE_RETRIEVAL_MAX_CHUNKS")
    )

    document_extract_max_chars: int = Field(
        120_000, validation_alias=AliasChoices("DOCUMENT_EXTRACT_MAX_CHARS")
    )
    document_extract_pdf_max_pages: int = Field(
        40, validation_alias=AliasChoices("DOCUMENT_EXTRACT_PDF_MAX_PAGES")
    )
    document_extract_csv_max_rows: int = Field(
        2000, validation_alias=AliasChoices("DOCUMENT_EXTRACT_CSV_MAX_ROWS")
    )
    document_extract_xlsx_max_rows_per_sheet: int = Field(
        500, validation_alias=AliasChoices("DOCUMENT_EXTRACT_XLSX_MAX_ROWS_PER_SHEET")
    )
    document_extract_xlsx_max_sheets: int = Field(
        12, validation_alias=AliasChoices("DOCUMENT_EXTRACT_XLSX_MAX_SHEETS")
    )
    document_extract_docx_max_table_rows: int = Field(
        2000, validation_alias=AliasChoices("DOCUMENT_EXTRACT_DOCX_MAX_TABLE_ROWS")
    )
    zip_extract_max_members: int = Field(
        160, validation_alias=AliasChoices("ZIP_EXTRACT_MAX_MEMBERS")
    )
    zip_extract_max_member_bytes: int = Field(
        2 * 1024 * 1024, validation_alias=AliasChoices("ZIP_EXTRACT_MAX_MEMBER_BYTES")
    )
    zip_extract_max_total_text_chars: int = Field(
        120_000, validation_alias=AliasChoices("ZIP_EXTRACT_MAX_TOTAL_TEXT_CHARS")
    )
    zip_extract_max_depth: int = Field(2, validation_alias=AliasChoices("ZIP_EXTRACT_MAX_DEPTH"))
    zip_extract_supported_suffixes: str = Field(
        (
            ".txt,.md,.mdx,.rst,.adoc,.log,.json,.jsonl,.jsonc,.csv,.tsv,.html,.htm,.xml,.rss,"
            ".svg,.yaml,.yml,.toml,.ini,.cfg,.conf,.properties,.lock,.lockb,.env,.py,.pyi,.js,"
            ".mjs,.cjs,.ts,.tsx,.jsx,.mts,.cts,.css,.scss,.sass,.less,.vue,.svelte,.astro,.sh,"
            ".bash,.zsh,.fish,.ps1,.bat,.cmd,.sql,.graphql,.gql,.proto,.tf,.tfvars,.hcl,.go,"
            ".mod,.sum,.rs,.rb,.php,.java,.kt,.kts,.swift,.c,.h,.cpp,.cxx,.hpp,.cs,.fs,.fsx,"
            ".r,.lua,.pl,.pm,.scala,.sbt,.gradle,.prisma,.ipynb,.pdf,.docx,.xlsx"
        ),
        validation_alias=AliasChoices("ZIP_EXTRACT_SUPPORTED_SUFFIXES"),
    )
    zip_extract_supported_filenames: str = Field(
        (
            ".gitignore,.gitattributes,.gitmodules,.dockerignore,.editorconfig,.npmrc,.nvmrc,"
            ".prettierrc,.prettierignore,.eslintrc,.eslintignore,.python-version,.ruby-version,"
            ".tool-versions,.env,.env.example,.env.local,.env.production,.env.development,"
            ".env.staging,.env.test,Dockerfile,Dockerfile.dev,Dockerfile.prod,Dockerfile.production,"
            "Makefile,Procfile,README,LICENSE,NOTICE,COPYING,CHANGELOG,CONTRIBUTING,SECURITY,"
            "CODEOWNERS,OWNERS,AUTHORS,requirements,Pipfile,Gemfile,Rakefile,Brewfile,Caddyfile,"
            "Jenkinsfile,justfile"
        ),
        validation_alias=AliasChoices("ZIP_EXTRACT_SUPPORTED_FILENAMES"),
    )

    @field_validator(
        "admin_bearer_token",
        "ops_event_ingest_token",
        "rams_health_bearer_token",
        "rams_readiness_bearer_token",
        "rams_qa_ingest_token",
        "aims_api_key",
        "rams_api_key",
        "openrouter_api_key",
        "cf_r2_access_key_id",
        "cf_r2_secret_access_key",
        "r2_read_access_key_id",
        "r2_read_secret_access_key",
        "database_password",
        "d1_api_key",
        "vectorize_api_token",
        "embeddings_api_token",
        "ai_search_api_token",
        "github_token",
        mode="before",
    )
    @classmethod
    def clean_secret_placeholder(cls, value: object) -> str:
        secret = str(value or "").strip().strip('"').strip("'")
        compact = secret.replace(" ", "")
        if compact.startswith("{{secret.") and compact.endswith("}}"):
            return ""
        return secret

    @field_validator("embeddings_model", mode="before")
    @classmethod
    def normalise_embeddings_model(cls, value: object) -> str:
        """Accept Koyeb-safe Workers AI model values and restore ``@cf``.

        Koyeb's environment editor rejects a value that begins with ``@``.
        Operators can therefore configure ``cf/...`` while HIVE presents the
        canonical Cloudflare Workers AI identifier internally.
        """

        model = str(value or "").strip().strip('"').strip("'").lstrip("/")
        if model.startswith("cf/"):
            return f"@{model}"
        return model

    @field_validator("ai_search_r2_prefix", mode="before")
    @classmethod
    def normalise_ai_search_r2_prefix(cls, value: object) -> str:
        """Normalise an R2 object-key prefix for Cloudflare AI Search.

        R2 prefixes are object-key prefixes rather than URL paths, so leading
        slashes are removed. A trailing slash is added for directory-like
        prefixes to prevent ``manifests-other/`` from matching ``manifests``.
        """

        raw = str(value or "").strip().replace("\\", "/").lstrip("/")
        parts = [part for part in raw.split("/") if part]
        if any(part in {".", ".."} for part in parts):
            raise ValueError("AI_SEARCH_R2_PREFIX must not contain path traversal segments")
        return f"{'/'.join(parts)}/" if parts else ""

    @field_validator(
        "cors_origins",
        "allowed_hosts",
        "r2_required_read_lanes",
        "ai_search_excluded_sources",
        "d1_reset_database_names",
        mode="before",
    )
    @classmethod
    def parse_comma_separated_list(cls, value: str | list[str]) -> list[str]:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @property
    def is_dev(self) -> bool:
        return self.app_env.lower() in {"dev", "development", "local", "test"}

    @property
    def expose_api_docs(self) -> bool:
        return self.is_dev or self.api_docs_enabled

    @property
    def effective_allowed_hosts(self) -> list[str]:
        hosts = [item.strip() for item in self.allowed_hosts if item.strip()]
        return hosts or ["*"]

    @property
    def sql_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        if self.database_host and self.database_user and self.database_name:
            from urllib.parse import quote_plus

            user = quote_plus(self.database_user)
            password = quote_plus(self.database_password)
            auth = f"{user}:{password}" if password else user
            port = f":{self.database_port}" if self.database_port else ""
            ssl = f"?sslmode={quote_plus(self.database_sslmode)}" if self.database_sslmode else ""
            return f"postgresql://{auth}@{self.database_host}{port}/{self.database_name}{ssl}"
        if self.database_enabled and self.is_dev:
            return "sqlite:///./local-data/hive.sqlite3"
        return ""

    @property
    def selected_database_backend(self) -> str:
        """Resolve the configured operational SQL backend consistently."""

        if self.database_backend != "auto":
            return self.database_backend
        if self.sql_database_url.startswith(("postgres://", "postgresql://")):
            return "postgres"
        if self.sql_database_url.startswith("sqlite"):
            return "sqlite"
        if self.database_d1_database_id:
            return "d1"
        return "unknown"

    @property
    def sql_database_configured(self) -> bool:
        if not self.database_enabled:
            return False
        if self.selected_database_backend == "d1":
            return bool(
                self.database_d1_database_id and self.d1_transport_configured
            )
        if self.selected_database_backend in {"postgres", "sqlite"}:
            return bool(self.sql_database_url)
        return False

    @property
    def r2_endpoint_url(self) -> str:
        if self.cf_r2_endpoint_url:
            return self.cf_r2_endpoint_url.strip().rstrip("/")
        if not self.cf_r2_account_id:
            return ""
        return f"https://{self.cf_r2_account_id.strip()}.r2.cloudflarestorage.com"

    _HIDDEN_R2_LANES: frozenset[str] = frozenset({"meta_system"})
    _PRIVATE_R2_LANES: frozenset[str] = frozenset(
        {"uploads", "repositories", "meta_system", "audits"}
    )

    @property
    def r2_ecosystem_lanes(self) -> list[dict[str, Any]]:
        # Lanes listed in _HIDDEN_R2_LANES are hidden from every consumer of this
        # property: the /ecosystem endpoint and the file API's per-lane
        # list/read/write routes. This mirrors the HIDDEN_BUCKETS registry in
        # services/bucket_manager.py. Internal readiness/monitoring code (e.g.
        # core/production.py, the MAST heartbeat reader in repo_health.py) must
        # resolve hidden lanes too, so it uses `r2_all_lanes`/`r2_lane()` below,
        # which deliberately do NOT apply this filter.
        return [
            item for item in self._r2_lane_registry() if item["lane"] not in self._HIDDEN_R2_LANES
        ]

    @property
    def r2_all_lanes(self) -> list[dict[str, Any]]:
        """Full R2 lane registry, including internal-only lanes such as
        `meta_system`. For internal readiness/monitoring resolution only -
        never expose this via a user-facing endpoint; use `r2_ecosystem_lanes`
        for anything reachable by the UI or file API."""
        return self._r2_lane_registry()

    def _r2_lane_registry(self) -> list[dict[str, Any]]:
        lanes = [
            (

                "uploads",
                self.cf_r2_bucket,
                self.cf_r2_public_base_url,
                "Primary HIVE upload/read bucket",
            ),
            (
                "audits",
                self.r2_bucket_audits,
                self.r2_public_base_url_audits,
                "RAMS/AIMS audit reports",
            ),
            ("blog", self.r2_bucket_blog, self.r2_public_base_url_blog, "Published blog artefacts"),
            (
                "blog_rss",
                self.r2_bucket_blog_rss,
                self.r2_public_base_url_blog_rss,
                "Blog RSS feed",
            ),
            (
                "meta_system",
                self.r2_bucket_meta_system,
                self.r2_public_base_url_meta_system,
                "System metadata",
            ),
            (
                "podcast",
                self.r2_bucket_podcast,
                self.r2_public_base_url_podcast,
                "Podcast audio/pages",
            ),
            (
                "podcast_rss",
                self.r2_bucket_podcast_rss_feeds,
                self.r2_public_base_url_podcast_rss,
                "Podcast RSS feeds",
            ),
            ("rss", self.r2_bucket_rss_feeds, self.r2_public_base_url_rss, "AI/news RSS feeds"),
            (
                "repositories",
                self.r2_bucket_repositories,
                self.r2_public_base_url_repositories,
                "Repository Manager temporary extraction archives",
            ),
            (
                "transcripts",
                self.r2_bucket_transcripts,
                self.r2_public_base_url_transcript,
                "Podcast transcripts",
            ),
        ]
        payload: list[dict[str, Any]] = []
        write_credentials_configured = bool(
            self.r2_endpoint_url
            and self.cf_r2_access_key_id
            and self.cf_r2_secret_access_key
        )
        if self.hive_r2_egress_enabled:
            from app.storage.sage_r2 import configured as sage_r2_configured
            write_credentials_configured = sage_r2_configured(self, False)
        read_credentials_configured = bool(
            write_credentials_configured
            or (
                self.r2_multi_bucket_read_enabled
                and self.r2_endpoint_url
                and self.r2_read_access_key_id
                and self.r2_read_secret_access_key
            )
        )
        if self.hive_r2_egress_enabled:
            read_credentials_configured = sage_r2_configured(self, True)
        for name, bucket, public_base_url, description in lanes:
            primary = name == "uploads"
            if name in self._PRIVATE_R2_LANES:
                public_base_url = ""
            configured = bool(bucket or public_base_url)
            readable = bool(bucket) and read_credentials_configured
            writable = bool(bucket) and write_credentials_configured and (
                primary or self.r2_multi_bucket_write_enabled
            )
            if writable:
                access_mode = "read_write"
            elif readable:
                access_mode = "read_only"
            elif configured:
                access_mode = "registry_only"
            else:
                access_mode = "unavailable"
            payload.append(
                {
                    "lane": name,
                    "bucket": bucket or None,
                    "public_base_url": public_base_url.rstrip("/") if public_base_url else None,
                    "configured": configured,
                    "description": description,
                    "primary_upload_lane": primary,
                    "readable": readable,
                    "writable": writable,
                    "access_mode": access_mode,
                    "chat_supported": readable,
                }
            )
        return payload

    def r2_lane(self, lane: str) -> dict[str, Any] | None:
        """Resolve a lane name against the user/UI-facing registry only.

        This is safe to call with untrusted input (e.g. a `lane` path param from
        the file API): hidden internal lanes such as `meta_system` will never
        resolve here. Internal callers that legitimately need a hidden lane
        (driven only by operator-configured env vars, never by a request) must
        use `internal_r2_lane()` instead.
        """
        clean_lane = (lane or "").strip().lower().replace("-", "_")
        aliases = {
            "upload": "uploads",
            "podcast_rss_feeds": "podcast_rss",
            "rss_feeds": "rss",
            "transcript": "transcripts",
        }
        clean_lane = aliases.get(clean_lane, clean_lane)
        for item in self.r2_ecosystem_lanes:
            if item["lane"] == clean_lane:
                return item
        return None

    def internal_r2_lane(self, lane: str) -> dict[str, Any] | None:
        """Resolve a lane name against the full registry, including hidden
        internal-only lanes (e.g. `meta_system`). Only call this with
        operator-configured lane names (settings/env values); never with
        user-supplied input, or a hidden lane could become reachable."""
        clean_lane = (lane or "").strip().lower().replace("-", "_")
        aliases = {
            "upload": "uploads",
            "podcast_rss_feeds": "podcast_rss",
            "rss_feeds": "rss",
            "transcript": "transcripts",
        }
        clean_lane = aliases.get(clean_lane, clean_lane)
        for item in self.r2_all_lanes:
            if item["lane"] == clean_lane:
                return item
        return None

    @property
    def r2_read_credentials_configured(self) -> bool:
        if self.hive_r2_egress_enabled:
            from app.storage.sage_r2 import configured
            return configured(self, True)
        return bool(
            self.r2_write_credentials_configured
            or (
                self.r2_multi_bucket_read_enabled
                and self.r2_endpoint_url
                and self.r2_read_access_key_id
                and self.r2_read_secret_access_key
            )
        )

    @property
    def r2_write_credentials_configured(self) -> bool:
        if self.hive_r2_egress_enabled:
            from app.storage.sage_r2 import configured
            return configured(self, False)
        return bool(
            self.r2_endpoint_url
            and self.cf_r2_access_key_id
            and self.cf_r2_secret_access_key
        )

    def public_url_for_r2_lane(self, lane: str, key: str) -> str | None:
        """Resolve a public object URL against the user/UI-facing registry only.

        Safe for untrusted `lane` input; hidden lanes (e.g. `meta_system`) never
        resolve here. See `internal_public_url_for_r2_lane()` for operator-config
        driven lookups that must be able to reach hidden lanes.
        """
        return self._public_url_for_lane(lane, key, self.r2_ecosystem_lanes)

    def internal_public_url_for_r2_lane(self, lane: str, key: str) -> str | None:
        """Like `public_url_for_r2_lane()`, but also resolves hidden internal-only
        lanes. Only call this with operator-configured lane names; never with
        user-supplied input."""
        return self._public_url_for_lane(lane, key, self.r2_all_lanes)

    def r2_reference_for_r2_lane(self, lane: str, key: str) -> str | None:
        """Resolve an authenticated R2 object reference for a user-facing lane."""
        return self._r2_reference_for_lane(lane, key, self.r2_ecosystem_lanes)

    def internal_r2_reference_for_r2_lane(self, lane: str, key: str) -> str | None:
        """Resolve an authenticated R2 reference including hidden internal lanes."""
        return self._r2_reference_for_lane(lane, key, self.r2_all_lanes)

    @staticmethod
    def _r2_reference_for_lane(lane: str, key: str, lanes: list[dict[str, Any]]) -> str | None:
        clean_lane = (lane or "").strip().lower().replace("-", "_")
        clean_key = (key or "").replace("\\", "/").lstrip("/")
        decoded_key = unquote(clean_key)
        if any(part in {"", ".", ".."} for part in decoded_key.split("/")) and clean_key:
            return None
        encoded_key = quote(clean_key, safe="/~")
        for item in lanes:
            if item["lane"] == clean_lane:
                bucket = str(item.get("bucket") or "").strip()
                if not bucket:
                    return None
                return f"r2://{bucket}/{encoded_key}" if encoded_key else f"r2://{bucket}"
        return None

    @staticmethod
    def _public_url_for_lane(lane: str, key: str, lanes: list[dict[str, Any]]) -> str | None:
        clean_lane = (lane or "").strip().lower().replace("-", "_")
        clean_key = (key or "").replace("\\", "/").lstrip("/")
        decoded_key = unquote(clean_key)
        if any(part in {"", ".", ".."} for part in decoded_key.split("/")) and clean_key:
            return None
        encoded_key = quote(clean_key, safe="/~")
        for item in lanes:
            if item["lane"] == clean_lane:
                base = item.get("public_base_url")
                return f"{base}/{encoded_key}" if base and encoded_key else base
        return None

    @property
    def required_r2_read_lane_names(self) -> list[str]:
        """Return canonical lanes that must be readable for production readiness.

        An explicit R2_REQUIRED_READ_LANES value wins. When it is omitted in
        production, every configured bucket lane is required so readiness cannot
        report green while a governed lane is registry-only.
        """

        requested = [
            item.strip().lower().replace("-", "_")
            for item in self.r2_required_read_lanes
            if item.strip()
        ]
        if not requested and not self.is_dev and self.production_require_r2:
            requested = [
                str(item["lane"]) for item in self.r2_all_lanes if item.get("bucket")
            ]
        canonical: list[str] = []
        for name in requested:
            # This list is entirely operator-configured (R2_REQUIRED_READ_LANES or
            # every bucket lane in production), never user input, so it is safe -
            # and necessary - to resolve against the full registry here.
            lane = self.internal_r2_lane(name)
            if lane and lane["lane"] not in canonical:
                canonical.append(str(lane["lane"]))
            elif not lane and name not in canonical:
                canonical.append(name)
        return canonical

    @property
    def configured_r2_ecosystem_lane_count(self) -> int:
        return sum(1 for item in self.r2_ecosystem_lanes if item.get("configured"))

    @property
    def zip_extract_supported_suffix_set(self) -> set[str]:
        return {
            item.strip().lower()
            for item in self.zip_extract_supported_suffixes.split(",")
            if item.strip()
        }

    @property
    def zip_extract_supported_filename_set(self) -> set[str]:
        return {
            item.strip().lower()
            for item in self.zip_extract_supported_filenames.split(",")
            if item.strip()
        }


@lru_cache
def get_settings() -> Settings:
    # BaseSettings resolves these values from defaults/environment at runtime.
    # MyPy treats validation_alias-backed Pydantic fields as constructor-required,
    # which is a false positive for Settings(). Keep the suppression at this single
    # framework boundary so adding a new environment-backed setting does not create
    # a spurious regression fingerprint.
    return Settings()  # type: ignore[call-arg]
