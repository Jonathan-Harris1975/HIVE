from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = ROOT / ".github" / "workflows" / "weekend-phase-launcher.yml"
TRUSTED_AUTOMATION = ROOT / ".github" / "workflows" / "trusted-automation.yml"


def test_every_weekend_phase_cron_has_a_dst_resolver_arm() -> None:
    workflow = LAUNCHER.read_text(encoding="utf-8")
    scheduled = set(re.findall(r'^\s*- cron: "([^"]+)"\s*$', workflow, re.MULTILINE))
    routed = set(re.findall(r'"([^"]+):\+(?:0100|0000)"', workflow))

    assert scheduled == routed


def test_obsolete_public_dast_schedule_is_retired_and_private_scan_moves_into_ci() -> None:
    workflow = LAUNCHER.read_text(encoding="utf-8")
    assert '21 1 1 * *' not in workflow
    assert '21 2 1 * *' not in workflow
    assert 'workflow="dast.yml"' not in workflow
    assert "Private API/ZAP security: included in the weekly CI dispatch" in workflow

    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "Validate private API security contract (network-isolated)" in ci
    assert "Run isolated private OWASP ZAP full scan" in ci
    assert "--network none" in ci
    assert "--network container:hive-private-security-fixture" in ci
    assert "zap-full-scan.py -t http://127.0.0.1:8080" in ci
    assert "github.event_name == 'workflow_dispatch'" in ci
    assert "hive-private-zap-" in ci

    council = (ROOT / ".github/workflows/council.yml").read_text(encoding="utf-8")
    assert 'Require exact-SHA isolated private security evidence' in council
    assert 'and .conclusion == "success"' in council
    assert 'hive-private-api-security-' in council and 'hive-private-zap-' in council


def test_trusted_weekend_sweeps_keep_two_reconciliation_slots_per_hour() -> None:
    workflow = TRUSTED_AUTOMATION.read_text(encoding="utf-8")

    assert '- cron: "12,42 22-23 * * 6"' in workflow
    assert '- cron: "12,42 0-5 * * 0"' in workflow


def test_repository_council_can_only_be_selected_by_manual_dispatch() -> None:
    workflow = LAUNCHER.read_text(encoding="utf-8")
    manual, scheduled = workflow.split('case "$phase" in', 1)[1].split("else", 1)
    assert 'council) workflow="council.yml"' in manual

    scheduled_resolver = scheduled.split('if [ -z "$phase" ]', 1)[0]
    assert 'workflow="council.yml"' not in scheduled_resolver
    assert "council-recovery" not in workflow

    crons = re.findall(r'^\s*- cron: "([^"]+)"\s*$', workflow, re.MULTILINE)
    assert crons and not any(cron.split()[-1] == "0" for cron in crons)
