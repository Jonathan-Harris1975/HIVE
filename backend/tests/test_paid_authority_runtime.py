"""Smoke the default-off authority and run its Node boundary acceptance."""

from __future__ import annotations

import asyncio
from pathlib import Path
import shutil
import subprocess

from app.services import paid_authority_runtime as runtime
from app.services.paid_authority_runtime import start_paid_authority


def test_paid_authority_off_when_no_permission_to_start(monkeypatch):
    monkeypatch.setenv("HIVE_PAID_AUTHORITY_ENABLED", "false")
    assert asyncio.run(start_paid_authority("production")) is None
    monkeypatch.setenv("HIVE_PAID_AUTHORITY_ENABLED", "true")
    assert asyncio.run(start_paid_authority("development")) is None
    assert asyncio.run(start_paid_authority("production")) is None


def test_node_authority_safety_and_contract():
    node = shutil.which("node")
    assert node, "the HIVE runtime requires Node for the optional authority"
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [node, "--test", "scripts/paid_authority.test.mjs"],
        cwd=root, check=False, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_launcher_passes_only_scoped_env_and_live_regional_id(monkeypatch):
    for key in runtime._SCOPED:
        monkeypatch.setenv(runtime._PREFIX + key, "fixture")
    monkeypatch.setenv("HIVE_PAID_AUTHORITY_ENABLED", "true")
    for name in runtime._KOYEB:
        monkeypatch.setenv(name, "fixture")
    monkeypatch.setenv("OPENROUTER_API_KEY", "not-for-lease-child")
    monkeypatch.delenv("KOYEB_REGIONAL_DEPLOYMENT_ID")
    launches = []
    async def launch(*args, **kwargs):
        launches.append(kwargs["env"])
        return object()

    monkeypatch.setattr(runtime.asyncio, "create_subprocess_exec", launch)
    assert asyncio.run(start_paid_authority("production")) is None
    assert not launches
    regional_id = "bcd1ac99-6a7b-4bd4-b75c-bb7ae4e88888"
    monkeypatch.setenv("KOYEB_REGIONAL_DEPLOYMENT_ID", regional_id)
    assert asyncio.run(start_paid_authority("production")) is not None
    assert launches[0]["KOYEB_REGIONAL_DEPLOYMENT_ID"] == regional_id
    assert "OPENROUTER_API_KEY" not in launches[0]
