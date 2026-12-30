from pathlib import Path

import pytest
from dotenv import dotenv_values
from pydantic import ValidationError

from app.core.config import Settings
from app.services.repo_health import _mast_monitor_mode, _targets


def test_production_shared_env_contains_no_secret_placeholders() -> None:
    text = Path("HIVE-PRODUCTION-SHARED.env").read_text()
    assert "{{ secret." not in text
    assert "ADMIN_BEARER_TOKEN=" not in text
    assert "OPENROUTER_API_KEY=" not in text
    assert "DATABASE_PASSWORD=" not in text
    assert "R2_SECRET_ACCESS_KEY=" not in text
    assert "RMS_API_KEY=" not in text
    assert "R2_BUCKET_META=" not in text
    # meta_system is a hidden internal control plane for the MAST Worker heartbeat
    # and wake-command queue. It is never exposed through HIVE's user-facing R2 lanes.
    assert dotenv_values("HIVE-PRODUCTION-SHARED.env").get("R2_BUCKET_META_SYSTEM")
    assert "FORWARDED_ALLOW_IPS=127.0.0.1" in text
    assert "FORWARDED_ALLOW_IPS=*" not in text


def test_koyeb_secrets_file_is_secrets_only() -> None:
    lines = [
        line.strip()
        for line in Path("HIVE-KOYEB-SECRETS-ONLY.env").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    keys = {line.split("=", 1)[0] for line in lines}
    assert keys == {
        "ADMIN_BEARER_TOKEN",
        "AIMS_API_KEY",
        "CF_WORKERS_AI_API",
        "D1_API_KEY",
        "D1_DATABASE_ID",
        "DATABASE_PASSWORD",
        "EMBEDDINGS_API_TOKEN",
        "GITHUB_TOKEN",
        "KOYEB_TOKEN",
        "KOYEB_SERVICE_ID_AIMS",
        "KOYEB_SERVICE_ID_RAMS",
        "KOYEB_SERVICE_ID_MAST",
        "KOYEB_SERVICE_ID_HIVE",
        "OPENROUTER_API_KEY",
        "OPS_EVENT_INGEST_TOKEN",
        "R2_ACCESS_KEY_ID",
        "R2_SECRET_ACCESS_KEY",
        "R2_READ_ACCESS_KEY_ID",
        "R2_READ_SECRET_ACCESS_KEY",
        "RMS_API_KEY",
        "VECTORIZE_API_TOKEN",
    }
    assert all("{{ secret." in line for line in lines)


def test_repo_shared_env_retains_operational_defaults() -> None:
    # Verify policy and shape without publishing deployment-specific settings.
    values = dotenv_values("HIVE-PRODUCTION-SHARED.env")
    assert values["DATABASE_AUTO_INIT"].lower() == "true"
    assert values["DATABASE_BACKEND"] == "d1"
    assert values["DATABASE_D1_DATABASE_ID"]
    assert values["AI_SEARCH_ENABLED"].lower() == "true"
    assert values["AI_SEARCH_MANAGE_SOURCE_FILTER"].lower() == "true"
    assert values["AI_SEARCH_R2_PREFIX"] == "manifests/"
    assert values["R2_BUCKET_REPOSITORIES"]
    assert not values.get("R2_PUBLIC_BASE_URL_REPOSITORIES")
    assert not values.get("R2_PUBLIC_BASE_URL_AUDITS")
    assert "*" not in values["ALLOWED_HOSTS"]
    assert values["MAST_MONITOR_MODE"] == "auto"
    assert values["REPOSITORY_GITHUB_REFRESH_ENABLED"].lower() == "true"


def test_settings_loads_synthetic_shared_env_file(tmp_path) -> None:
    template = tmp_path / "shared.env"
    template.write_text(
        "APP_ENV=development\n"
        "APP_VERSION=fixture-version\n"
        "DATABASE_AUTO_INIT=true\n"
        "DATABASE_BACKEND=d1\n"
        "DATABASE_D1_DATABASE_ID=00000000-0000-4000-8000-000000000000\n"
        "R2_BUCKET_REPOSITORIES=fixture-repositories\n"
        "R2_BUCKET_META_SYSTEM=fixture-control\n"
        "AI_SEARCH_ENABLED=true\n"
        "AI_SEARCH_INSTANCE=fixture-index\n"
        "AI_SEARCH_MANAGE_SOURCE_FILTER=true\n"
        "AI_SEARCH_R2_PREFIX=manifests/\n"
        "AI_SEARCH_EXCLUDED_SOURCES=fixture-art,fixture-audio,fixture-images\n"
        "ALLOWED_HOSTS=ui.example.invalid,api.example.invalid\n"
        "AIMS_OPERATIONAL_HEALTH_URL=https://aims.example.invalid/readyz\n"
        "AIMS_UI_HEALTH_URL=https://chat.example.invalid/livez\n"
        "AIMS_UI_READINESS_URL=https://chat.example.invalid/readyz\n"
        "MAST_MONITOR_MODE=auto\n"
        "REPOSITORY_GITHUB_REFRESH_ENABLED=true\n"
        "RAMS_PRIVATE_MESH=false\n"
        "RAMS_BASE_URL=https://legacy.example.invalid\n"
    )
    private_origin = "http://rams.fixture.internal:8000"
    settings = Settings(_env_file=template, RAMS_PRIVATE_MESH=True,
                        RAMS_BASE_URL=private_origin, RAMS_HEALTH_URL=private_origin + "/livez",
                        RAMS_READINESS_URL=private_origin + "/readiness")
    assert settings.app_version == "fixture-version"
    assert settings.database_auto_init is True
    assert settings.database_backend == "d1"
    assert settings.database_d1_database_id == "00000000-0000-4000-8000-000000000000"
    assert settings.r2_bucket_repositories == "fixture-repositories"
    assert settings.r2_public_base_url_repositories == ""
    assert settings.r2_public_base_url_audits == ""
    assert settings.ai_search_enabled is True
    assert settings.ai_search_instance == "fixture-index"
    assert settings.ai_search_manage_source_filter is True
    assert settings.ai_search_r2_prefix == "manifests/"
    assert settings.ai_search_excluded_sources == ["fixture-art", "fixture-audio", "fixture-images"]
    assert {"art", "blog_images", "brand_assets"}.isdisjoint(
        {item["lane"] for item in settings.r2_all_lanes}
    )
    assert settings.r2_lane("meta") is None
    assert settings.r2_lane("meta_system") is None
    assert settings.effective_allowed_hosts == ["ui.example.invalid", "api.example.invalid"]
    assert settings.aims_operational_health_url == "https://aims.example.invalid/readyz"
    assert settings.aims_ui_health_url == "https://chat.example.invalid/livez"
    assert settings.aims_ui_readiness_url == "https://chat.example.invalid/readyz"
    assert settings.mast_monitor_mode == "auto"
    assert settings.repository_github_refresh_enabled is True
    assert settings.rams_private_mesh is True
    assert settings.rams_base_url == private_origin
    assert settings.rams_health_url == private_origin + "/livez"
    assert settings.rams_readiness_url == private_origin + "/readiness"
    # Production rejects absent route configuration and synthetic non-provisioned
    # endpoints. Exact deployed-address acceptance is covered independently.
    with pytest.raises(ValidationError, match="Production RAMS"):
        Settings(_env_file=None, APP_ENV="production")
    with pytest.raises(ValidationError, match="exact provisioned private origin"):
        Settings(_env_file=template, APP_ENV="production", RAMS_PRIVATE_MESH=True,
                 RAMS_BASE_URL=private_origin)


def test_mast_auto_monitoring_uses_koyeb_control_plane_for_worker() -> None:
    settings = Settings(
        app_env="test",
        mast_monitor_mode="auto",
        koyeb_token="test-token",
        koyeb_service_id_mast="mast-service",
    )
    mast_target = next(target for target in _targets(settings) if target.repo == "MAST")

    assert _mast_monitor_mode(settings, mast_target) == "koyeb"


def test_mast_auto_monitoring_prefers_configured_durable_heartbeat() -> None:
    settings = Settings(
        app_env="test",
        mast_monitor_mode="auto",
        koyeb_token="test-token",
        koyeb_service_id_mast="mast-service",
        cf_r2_endpoint_url="https://example.r2.cloudflarestorage.com",
        cf_r2_access_key_id="access",
        cf_r2_secret_access_key="secret",
        r2_bucket_meta_system="fixture-control",
    )
    mast_target = next(target for target in _targets(settings) if target.repo == "MAST")
    assert _mast_monitor_mode(settings, mast_target) == "r2"


def test_mast_auto_monitoring_ignores_legacy_http_urls_without_worker_credentials() -> None:
    settings = Settings(
        app_env="test",
        mast_monitor_mode="auto",
        mast_health_url="https://mast.example/health",
        mast_status_url="https://mast.example/status",
    )
    mast_target = next(target for target in _targets(settings) if target.repo == "MAST")

    assert mast_target.health_url == "https://mast.example/health"
    assert _mast_monitor_mode(settings, mast_target) == "disabled"


def test_mast_http_monitoring_requires_explicit_mode() -> None:
    settings = Settings(
        app_env="test",
        mast_monitor_mode="http",
        mast_health_url="https://mast.example/health",
    )
    mast_target = next(target for target in _targets(settings) if target.repo == "MAST")

    assert _mast_monitor_mode(settings, mast_target) == "http"


def test_start_script_does_not_trust_all_forwarded_headers_by_default() -> None:
    text = Path("scripts/start.sh").read_text()
    assert 'FORWARDED_ALLOW_IPS="${FORWARDED_ALLOW_IPS:-127.0.0.1}"' in text
    assert 'FORWARDED_ALLOW_IPS="${FORWARDED_ALLOW_IPS:-*}"' not in text


def test_canonical_settings_module_is_the_only_repository_config_module() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    config_modules = sorted(
        path.relative_to(repo_root).as_posix()
        for path in repo_root.rglob("config.py")
        if ".venv" not in path.parts and "site-packages" not in path.parts
    )

    assert config_modules == ["backend/app/core/config.py"]
    assert not (repo_root / "config.py").exists()
