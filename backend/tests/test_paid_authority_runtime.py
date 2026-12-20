"""Smoke the default-off authority and run its Node boundary acceptance."""

from __future__ import annotations

import asyncio
from pathlib import Path
import shutil
import subprocess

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
        [node, "--test", "scripts/paid_authority.test.mjs", "scripts/paid_attempt_custody.test.mjs"],
        cwd=root, check=False, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
