"""Routing defaults must never substitute for the explicitly configured live route."""
import importlib.util
import os
import subprocess
from pathlib import Path

import pytest

from app.core.config import Settings
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[2]
_RUNTIME_ROUTE_KEYS = ("RAMS_PRIVATE_MESH", "RAMS_BASE_URL", "RAMS_HEALTH_URL", "RAMS_READINESS_URL")
_TEMPLATE = ("APP_ENV=production\nAPP_NAME=fixture\nRAMS_PRIVATE_MESH=false\n"
             "RAMS_BASE_URL=https://legacy.invalid\nrams_health_url=https://legacy.invalid/livez\n"
             "RAMS_READINESS_URL=https://legacy.invalid/readiness\n")


def _module(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("script,fn", [("preflight_production.py", "load_defaults"),
                                        ("restore_operations_report.py", "load_report_defaults")])
def test_shared_loaders_never_supply_rams_routing(monkeypatch, tmp_path, script, fn):
    module = _module(ROOT / "scripts" / script)
    template = tmp_path / "synthetic.env"
    template.write_text(_TEMPLATE)
    monkeypatch.setattr(os, "environ", dict(os.environ))
    for key in (*_RUNTIME_ROUTE_KEYS, "rams_health_url", "APP_NAME", "APP_ENV"):
        monkeypatch.delenv(key, raising=False)
    getattr(module, fn)(template)
    assert os.environ["APP_NAME"] == "fixture"
    assert os.environ["APP_ENV"] == "production"
    assert not any(key in os.environ for key in (*_RUNTIME_ROUTE_KEYS, "rams_health_url"))
    with pytest.raises(ValidationError, match="Production RAMS"):
        Settings(_env_file=None)
    live = "http://rams.static-helaina.internal:8000"
    monkeypatch.setenv("RAMS_BASE_URL", live)
    monkeypatch.setenv("RAMS_PRIVATE_MESH", "true")
    getattr(module, fn)(template)
    assert os.environ["RAMS_BASE_URL"] == live
    assert os.environ["RAMS_PRIVATE_MESH"] == "true"
    settings = Settings(_env_file=None)
    assert settings.rams_health_url == live + "/livez"
    assert settings.rams_readiness_url == live + "/readiness"


def test_start_script_never_imports_template_routing(tmp_path):
    template = tmp_path / "synthetic.env"
    template.write_text(_TEMPLATE)
    fake = tmp_path / "uvicorn"
    fake.write_text("""#!/bin/sh
printf '%s|%s|%s|%s|%s|%s\\n' "${APP_NAME:-none}" "${RAMS_PRIVATE_MESH:-none}" "${RAMS_BASE_URL:-none}" "${RAMS_HEALTH_URL:-none}" "${rams_health_url:-none}" "${RAMS_READINESS_URL:-none}"
""")
    fake.chmod(0o700)
    env = {"PATH": str(tmp_path) + ":/usr/bin:/bin", "HIVE_PRODUCTION_ENV_FILE": str(template)}
    run = subprocess.run(["sh", str(ROOT / "scripts/start.sh")], env=env, capture_output=True, text=True, check=True)
    assert run.stdout.strip() == "fixture|none|none|none|none|none"
    live = "http://rams.fixture.internal:8000"
    run = subprocess.run(["sh", str(ROOT / "scripts/start.sh")],
                         env={**env, "RAMS_PRIVATE_MESH": "true", "RAMS_BASE_URL": live,
                              "RAMS_HEALTH_URL": live + "/livez"}, capture_output=True, text=True, check=True)
    assert run.stdout.strip() == f"fixture|true|{live}|{live}/livez|none|none"
