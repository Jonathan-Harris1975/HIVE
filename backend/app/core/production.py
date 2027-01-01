from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from urllib.parse import urlparse

from app.core.config import Settings
from app.core.governed_repositories import GOVERNED_REPOSITORY_ID_SET


@dataclass(frozen=True)
class ReadinessCheck:
    name: str
    status: str
    message: str
    required: bool = False


@dataclass(frozen=True)
class ReadinessReport:
    ready: bool
    environment: str
    app_version: str
    checks: tuple[ReadinessCheck, ...]

    @property
    def errors(self) -> tuple[ReadinessCheck, ...]:
        return tuple(item for item in self.checks if item.status == "error")

    @property
    def warnings(self) -> tuple[ReadinessCheck, ...]:
        return tuple(item for item in self.checks if item.status == "warning")

    def public_payload(self) -> dict[str, object]:
        return {
            "ready": self.ready,
            "environment": self.environment,
            "app_version": self.app_version,
            "error_count": len(self.errors),
            "warning_count": len(self.warnings),
        }

    def detailed_payload(self) -> dict[str, object]:
        payload = self.public_payload()
        payload["checks"] = [asdict(item) for item in self.checks]
        return payload


class ProductionConfigurationError(RuntimeError):
    pass


_BASE64_JSON_OVERHEAD_BYTES = 16 * 1024


def minimum_base64_request_body_bytes(max_upload_bytes: int) -> int:
    """Minimum JSON body ceiling required to carry the maximum Base64 upload."""
    upload_bytes = max(0, int(max_upload_bytes))
    encoded_bytes = 4 * ((upload_bytes + 2) // 3)
    return encoded_bytes + _BASE64_JSON_OVERHEAD_BYTES


def _configured_runtime_secret(value: object) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    compact = text.lower().replace(" ", "")
    return not (compact.startswith("{{secret.") and compact.endswith("}}"))


def _check(
    name: str, ok: bool, success: str, failure: str, *, required: bool = False
) -> ReadinessCheck:
    if ok:
        return ReadinessCheck(name=name, status="ok", message=success, required=required)
    return ReadinessCheck(
        name=name,
        status="error" if required else "warning",
        message=failure,
        required=required,
    )


def build_readiness_report(settings: Settings) -> ReadinessReport:
    production = not settings.is_dev
    checks: list[ReadinessCheck] = []

    token = settings.admin_bearer_token.strip()
    token_valid = token not in {"", "change-me-local-only"} and len(token) >= 32
    checks.append(
        _check(
            "admin_bearer_token",
            token_valid or not production,
            "Admin bearer token is configured.",
            "Production requires a unique ADMIN_BEARER_TOKEN of at least 32 characters.",
            required=production,
        )
    )

    origins = [item.strip() for item in settings.cors_origins if item.strip()]
    invalid_origins = [item for item in origins if not _valid_origin(item, production=production)]
    checks.append(
        _check(
            "cors_origins",
            not invalid_origins,
            "CORS origins are explicit and valid.",
            "CORS_ORIGINS contains wildcard, localhost, or a non-HTTPS production origin.",
            required=production,
        )
    )

    allowed_hosts = settings.effective_allowed_hosts
    wildcard_hosts = [host for host in allowed_hosts if "*" in host]
    checks.append(
        _check(
            "allowed_hosts",
            not (production and settings.trusted_hosts_enabled and wildcard_hosts),
            "Trusted hosts are restricted to explicitly configured exact hostnames.",
            (
                "Production ALLOWED_HOSTS must contain exact hostnames only; "
                f"wildcard entries are not permitted: {', '.join(wildcard_hosts)}"
            ),
            required=production and settings.trusted_hosts_enabled,
        )
    )

    ops_token = settings.ops_event_ingest_token.strip()
    ops_token_valid = bool(ops_token) and len(ops_token) >= 32
    checks.append(
        _check(
            "ops_event_ingest",
            not settings.ops_event_ingest_enabled or ops_token_valid,
            "Operational event ingestion is disabled or protected by a dedicated token.",
            "OPS_EVENT_INGEST_ENABLED=true requires OPS_EVENT_INGEST_TOKEN of at least 32 characters.",
            required=production and settings.ops_event_ingest_enabled,
        )
    )

    rams_qa_token = settings.rams_qa_ingest_token.strip()
    rams_qa_token_valid = bool(rams_qa_token) and len(rams_qa_token) >= 32
    checks.append(
        _check(
            "rams_qa_ingest",
            not settings.rams_qa_ingest_enabled or rams_qa_token_valid,
            "RAMS QA-event ingestion is disabled or protected by a dedicated token.",
            "RAMS_QA_INGEST_ENABLED=true requires RAMS_QA_INGEST_TOKEN of at least 32 characters.",
            required=production and settings.rams_qa_ingest_enabled,
        )
    )

    mast_mode = settings.mast_monitor_mode.strip().lower()
    koyeb_monitor_ready = bool(settings.koyeb_token.strip()) and bool(
        settings.koyeb_service_id_mast.strip()
    )
    if settings.hive_koyeb_egress_enabled:
        from app.services.sage_koyeb import configured as sage_koyeb_configured
        koyeb_monitor_ready = sage_koyeb_configured(settings, wake=False)
    r2_monitor_ready = (
        bool(settings.r2_bucket_meta_system.strip())
        and bool(settings.mast_state_object_key.strip())
        and settings.r2_read_credentials_configured
    )
    mast_monitor_ready = (
        mast_mode == "disabled"
        or (mast_mode in {"auto", "koyeb"} and koyeb_monitor_ready)
        or (mast_mode in {"auto", "r2"} and r2_monitor_ready)
        or (mast_mode == "http" and bool(settings.mast_health_url.strip()))
    )
    checks.append(
        _check(
            "mast_monitoring",
            mast_monitor_ready,
            "MAST monitoring contract is configured.",
            "MAST_MONITOR_MODE must be disabled, a configured Koyeb service probe, HTTP probe, or R2 heartbeat fallback.",
            required=production and settings.repo_health_enabled,
        )
    )


    koyeb_wake_ready = bool(
        settings.koyeb_token.strip()
        and settings.koyeb_service_id_aims.strip()
        and settings.koyeb_service_id_rams.strip()
    )
    if settings.hive_koyeb_egress_enabled:
        koyeb_wake_ready = (sage_koyeb_configured(settings, wake=True)
                            and settings.rams_guarded_wake_enabled
                            and settings.hive_r2_egress_enabled
                            and settings.r2_write_credentials_configured)
    checks.append(
        _check(
            "service_wake_control",
            koyeb_wake_ready,
            ("SAGE AIMS wake and independent guarded RAMS wake are configured." if settings.hive_koyeb_egress_enabled else "HIVE can resume AIMS/RAMS directly through Koyeb."),
            ("SAGE requires distinct AIMS wake role and guarded RAMS wake through typed R2." if settings.hive_koyeb_egress_enabled else "Configure KOYEB_TOKEN plus KOYEB_SERVICE_ID_AIMS and KOYEB_SERVICE_ID_RAMS in HIVE."),
            required=production and settings.repo_health_enabled,
        )
    )


    rams_readiness_requires_token = bool(
        settings.repo_health_enabled
        and settings.rams_readiness_url.strip()
        and not settings.rams_readiness_bearer_token.strip()
        and not settings.rams_health_bearer_token.strip()
    )
    if settings.hive_service_health_sage_enabled:
        from app.services.sage_service_health import configured as sage_service_health_configured
        rams_readiness_requires_token = not sage_service_health_configured(settings)
    checks.append(
        _check(
            "rams_readiness_auth",
            not rams_readiness_requires_token,
            "RAMS readiness auth is configured or not required.",
            "RAMS_READINESS_URL is configured but no RAMS_READINESS_BEARER_TOKEN/RAMS_HEALTH_BEARER_TOKEN/RMS_API_KEY is available.",
            required=production and settings.repo_health_enabled and bool(settings.rams_readiness_url.strip()),
        )
    )


    execution_gate_ready = (
        not settings.execution_adapters_enabled
        or bool(settings.execution_adapters_require_approval)
    )
    checks.append(
        _check(
            "execution_adapters",
            execution_gate_ready,
            "Execution adapters are enabled behind the human approval gate or disabled by configuration.",
            "EXECUTION_ADAPTERS_ENABLED=true must keep EXECUTION_ADAPTERS_REQUIRE_APPROVAL=true for this controlled production service.",
            required=production and settings.execution_adapters_enabled,
        )
    )



    checks.append(
        _check(
            "openrouter",
            settings.openrouter_transport_configured or not settings.production_require_openrouter,
            "OpenRouter is configured.",
            "OPENROUTER_API_KEY is missing while PRODUCTION_REQUIRE_OPENROUTER=true.",
            required=production and settings.production_require_openrouter,
        )
    )

    r2_values = (
        settings.r2_endpoint_url,
        settings.cf_r2_access_key_id,
        settings.cf_r2_secret_access_key,
        settings.cf_r2_bucket,
    )
    r2_any = any(r2_values[:3])
    r2_complete = all(r2_values)
    if settings.hive_r2_egress_enabled:
        r2_any = True
        r2_complete = bool(settings.cf_r2_bucket and settings.r2_read_credentials_configured
                           and settings.r2_write_credentials_configured)
    r2_required = production and settings.production_require_r2
    checks.append(
        _check(
            "r2",
            r2_complete or (not r2_any and not settings.production_require_r2),
            "Primary R2 upload storage is configured.",
            ("SAGE R2 requires its distinct read/write caller identities and upload bucket."
             if settings.hive_r2_egress_enabled else
             "R2 configuration is missing or partial. Check account ID, access key, secret, and bucket."),
            required=r2_required or (production and r2_any),
        )
    )

    configured_lanes = {str(item["lane"]): item for item in settings.r2_all_lanes}
    required_lane_names = settings.required_r2_read_lane_names
    non_primary_buckets_configured = any(
        bool(item.get("bucket")) and not bool(item.get("primary_upload_lane"))
        for item in configured_lanes.values()
    )
    multi_bucket_read_required = bool(
        settings.r2_multi_bucket_read_enabled
        and (settings.production_require_r2 or non_primary_buckets_configured or required_lane_names)
    )
    multi_bucket_read_complete = bool(
        settings.r2_write_credentials_configured
        or (settings.r2_read_access_key_id and settings.r2_read_secret_access_key)
    )
    if settings.hive_r2_egress_enabled:
        multi_bucket_read_complete = settings.r2_read_credentials_configured
    checks.append(
        _check(
            "r2_multi_bucket_read",
            not multi_bucket_read_required or multi_bucket_read_complete,
            "Scoped multi-bucket R2 read access is configured.",
            "R2 multi-bucket read access is enabled but neither shared write credentials nor read-only credentials are complete.",
            required=production and multi_bucket_read_required,
        )
    )

    unknown_required_lanes = [name for name in required_lane_names if name not in configured_lanes]
    unreadable_required_lanes = [
        name
        for name in required_lane_names
        if name in configured_lanes and not bool(configured_lanes[name].get("readable"))
    ]
    lane_contract_ok = not unknown_required_lanes and not unreadable_required_lanes
    lane_failure_parts: list[str] = []
    if unknown_required_lanes:
        lane_failure_parts.append(f"unknown lanes: {', '.join(unknown_required_lanes)}")
    if unreadable_required_lanes:
        lane_failure_parts.append(f"unreadable lanes: {', '.join(unreadable_required_lanes)}")
    checks.append(
        _check(
            "r2_required_lanes",
            lane_contract_ok,
            f"All {len(required_lane_names)} required R2 lanes have server-side read access.",
            "Required R2 lane contract is incomplete (" + "; ".join(lane_failure_parts) + ").",
            required=production and settings.production_require_r2 and bool(required_lane_names),
        )
    )

    pending_lane = configured_lanes.get(settings.model_registry_pending_r2_lane.strip().lower())
    model_registry_pending_ready = bool(
        settings.model_registry_pending_r2_prefix.strip()
        and pending_lane
        and pending_lane.get("writable")
    )
    checks.append(
        _check(
            "model_registry_pending_store",
            not settings.d1_enabled or model_registry_pending_ready,
            "Model Registry has an externally durable R2 reconciliation store.",
            (
                "D1-backed Model Registry requires a writable R2 pending-operation lane and "
                "MODEL_REGISTRY_PENDING_R2_PREFIX."
            ),
            required=production and settings.d1_enabled,
        )
    )

    database_ready = settings.sql_database_configured
    database_required = production and settings.production_require_database
    checks.append(
        _check(
            "database",
            database_ready
            or (not settings.database_enabled and not settings.production_require_database),
            "SQL persistence is configured.",
            "SQL persistence is enabled or required, but the selected backend settings are incomplete.",
            required=database_required or (production and settings.database_enabled),
        )
    )

    d1_complete = bool(settings.d1_transport_configured and settings.d1_database_id)
    checks.append(
        _check(
            "d1",
            not settings.d1_enabled or d1_complete,
            "D1 configuration is coherent.",
            "D1_ENABLED=true but account, token, or database ID is missing.",
            required=production and settings.d1_enabled,
        )
    )

    refresh_sources_valid = False
    refresh_source_count = 0
    required_refresh_ids = GOVERNED_REPOSITORY_ID_SET
    try:
        refresh_sources = json.loads(settings.repository_github_sources_json or "{}")
        refresh_sources_valid = bool(
            isinstance(refresh_sources, dict)
            and set(refresh_sources) == required_refresh_ids
            and all(
                isinstance(repository_id, str)
                and repository_id.strip()
                and isinstance(github_slug, str)
                and github_slug.count("/") == 1
                and all(part.strip() for part in github_slug.split("/", 1))
                for repository_id, github_slug in refresh_sources.items()
            )
        )
        refresh_source_count = len(refresh_sources) if isinstance(refresh_sources, dict) else 0
    except json.JSONDecodeError:
        refresh_sources_valid = False
    from app.services import sage_github_archive
    if sage_github_archive.selected(settings):
        from app.core.governed_repositories import DEFAULT_GITHUB_SOURCES
        refresh_sources_valid = refresh_sources_valid and refresh_sources == DEFAULT_GITHUB_SOURCES and settings.repository_github_branch.strip() == "main"
    refresh_ready = bool(
        not settings.repository_github_refresh_enabled
        or (
            refresh_sources_valid
            and sage_github_archive.configured(settings)
            and settings.repository_github_branch.strip()
        )
    )
    checks.append(
        _check(
            "repository_github_refresh",
            refresh_ready,
            (
                f"Monthly governed repository refresh is configured for all {refresh_source_count} governed GitHub repositories."
                if settings.repository_github_refresh_enabled
                else "Monthly governed repository refresh is disabled."
            ),
            (
                "REPOSITORY_GITHUB_REFRESH_ENABLED=true requires the complete eight-repository "
                "REPOSITORY_GITHUB_SOURCES_JSON catalogue, GITHUB_TOKEN and REPOSITORY_GITHUB_BRANCH."
            ),
            required=production and settings.repository_github_refresh_enabled,
        )
    )

    repository_bulk_ready = bool(
        settings.repository_bulk_max_count >= len(GOVERNED_REPOSITORY_ID_SET)
        and settings.repository_bulk_max_total_bytes >= settings.max_upload_bytes
        and 1 <= settings.repository_bulk_concurrency <= settings.repository_bulk_max_count
    )
    checks.append(
        _check(
            "repository_bulk_ingestion",
            repository_bulk_ready,
            "Repository bulk-ingestion limits can accept the governed estate with bounded concurrency.",
            (
                "Repository bulk-ingestion limits must allow at least the eight governed repositories, "
                "a batch at least as large as one upload, and bounded concurrency no greater than the batch count."
            ),
            required=production and settings.repository_manager_enabled,
        )
    )

    repository_scope_ready = bool(
        0 < settings.repository_improvement_max_change_ratio <= 0.12
        and settings.repository_improvement_max_change_files >= 1
        and 1 <= settings.repository_improvement_max_work_passes <= 8
    )
    checks.append(
        _check(
            "repository_improvement_scope",
            repository_scope_ready,
            (
                "Repository improvement work scope is bounded independently of Council quality tolerance "
                f"({settings.repository_improvement_max_change_ratio:.0%} per pass, "
                f"absolute ceiling {settings.repository_improvement_max_change_files} files)."
            ),
            (
                "Repository improvement work scope must be positive, no greater than 12% per pass, "
                "and use a finite absolute file ceiling/work-pass cap."
            ),
            required=production and settings.repository_manager_enabled,
        )
    )

    from app.services import sage_semantic
    vectorize_complete = bool(
        settings.vectorize_account_id
        and settings.vectorize_api_token
        and settings.vectorize_index_name
    )
    if sage_semantic.selected(settings, "vectorize"):
        vectorize_complete = sage_semantic.configured(settings, "vector_info") and sage_semantic.configured(settings, "vector_upsert")
    checks.append(
        _check(
            "vectorize",
            not settings.vectorize_enabled or vectorize_complete,
            "Vectorize configuration is coherent.",
            "VECTORIZE_ENABLED=true but account, token, or index name is missing.",
            required=production and settings.vectorize_enabled,
        )
    )

    embeddings_complete = bool(
        settings.embeddings_account_id
        and settings.embeddings_api_token
        and settings.embeddings_model
    )
    if sage_semantic.selected(settings, "embeddings"):
        embeddings_complete = sage_semantic.configured(settings, "embed")
    checks.append(
        _check(
            "embeddings",
            not settings.embeddings_enabled or embeddings_complete,
            "Embeddings configuration is coherent.",
            "EMBEDDINGS_ENABLED=true but account, token, or model is missing.",
            required=production and settings.embeddings_enabled,
        )
    )

    if sage_semantic.selected(settings, "ai_search"):
        checks.append(_check(
            "ai_search_sage_transport",
            not settings.ai_search_enabled or sage_semantic.configured(settings, "search_list"),
            "Scoped SAGE AI Search read transport is coherent.",
            "SAGE AI Search read transport is incomplete or a legacy provider key remains configured.",
            required=production and settings.ai_search_enabled,
        ))

    minimum_request_body_bytes = minimum_base64_request_body_bytes(settings.max_upload_bytes)
    checks.append(
        _check(
            "request_body_limit",
            settings.max_request_body_bytes >= minimum_request_body_bytes,
            "Request body limit accommodates the configured Base64 upload limit and JSON framing.",
            (
                "MAX_REQUEST_BODY_BYTES is too small for MAX_UPLOAD_BYTES over the Base64 JSON endpoint; "
                f"configure at least {minimum_request_body_bytes} bytes."
            ),
            required=production,
        )
    )

    if settings.hive_sage_only_required:
        from app.core.sage_only import violations
        missing = violations(settings)
        checks.append(_check(
            "sage_only_application_config",
            not missing,
            "Strict SAGE application configuration verified (not host egress enforcement).",
            "Strict SAGE application configuration incomplete: " + ", ".join(missing),
            required=True,
        ))
    errors = tuple(item for item in checks if item.status == "error")
    return ReadinessReport(
        ready=not errors,
        environment=settings.app_env,
        app_version=settings.app_version,
        checks=tuple(checks),
    )


def enforce_production_readiness(settings: Settings) -> ReadinessReport:
    report = build_readiness_report(settings)
    if (not settings.is_dev or settings.hive_sage_only_required) and not report.ready:
        summary = "; ".join(f"{item.name}: {item.message}" for item in report.errors)
        raise ProductionConfigurationError(f"HIVE production configuration is invalid: {summary}")
    return report


def _valid_origin(origin: str, *, production: bool) -> bool:
    if origin == "*":
        return False
    parsed = urlparse(origin)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    host = (parsed.hostname or "").lower()
    return not (
        production and (parsed.scheme != "https" or host in {"localhost", "127.0.0.1", "::1"})
    )
