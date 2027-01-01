from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).parents[2]
WATCHER_PATH = ROOT / ".github/workflows/koyeb-deployment-watch.yml"
CI_PATH = ROOT / ".github/workflows/ci.yml"
DAST_PATH = ROOT / ".github/workflows/dast.yml"


def _step(text: str, name: str) -> str:
    match = re.search(
        rf"      - name: {re.escape(name)}\n(?P<body>[\s\S]*?)(?=\n      - (?:name:|uses:|if:)|\n\n  [a-zA-Z_]|\Z)",
        text,
    )
    assert match is not None, f"workflow step not found: {name}"
    return match.group("body")


def test_immutable_watcher_cannot_wake_or_attest_an_unpromoted_source() -> None:
    text = WATCHER_PATH.read_text(encoding="utf-8")
    assert "name: HIVE immutable provider observation" in text
    observe = _step(text, "Observe exact configured immutable HIVE runtime (read only)")
    assert "KOYEB_SERVICE:" not in observe and "KOYEB_TOKEN:" not in observe
    assert "id-token: write" in text
    assert "HIVE_RUNTIME_IMAGE_SOURCE_SHA:" in observe and "HIVE_RUNTIME_IMAGE_REF:" in observe
    assert "EXPECTED_DEPLOYMENT_SHA: ${{ github.event.workflow_run.head_sha || github.sha }}" in observe
    assert "python3 .github/scripts/observe_sage_immutable_release.py" in observe
    assert "hive-immutable-runtime-observation-" in text
    for prohibited in (
        "services exec", "instances exec", "services resume", "ECOSYSTEM_SMOKE_DISPATCH_TOKEN",
        "production-deployment-green", "hive-deployment-attestation-",
    ):
        assert prohibited not in text


def test_d1_workflow_is_neutral_and_lifecycle_recognises_observer() -> None:
    preflight = (ROOT / ".github/workflows/preflight-governance-worker-d1.yml").read_text(encoding="utf-8")
    assert "hive-worker-d1-preflight-deferred-" in preflight
    assert "observe_sage_immutable_release.py" in preflight
    assert "KOYEB_SERVICE:" not in preflight and "KOYEB_TOKEN:" not in preflight
    assert "id-token: write" in preflight
    assert "services exec" not in preflight and "instances exec" not in preflight
    assert "recovery.d1.preflight" not in preflight
    lifecycle = (ROOT / ".github/workflows/lifecycle-evidence.yml").read_text(encoding="utf-8")
    assert '- "HIVE immutable provider observation"' in lifecycle
    assert '"HIVE immutable provider observation"]' in lifecycle


def test_ci_scans_the_built_hive_image_and_retains_the_report() -> None:
    text = CI_PATH.read_text(encoding="utf-8")
    scan = _step(text, "Scan built production image for fixable high-severity vulnerabilities")
    evidence = _step(text, "Retain production image vulnerability report")

    assert "docker build --target runtime -t hive:ci" in text
    assert ".ci-tools/bin/trivy image hive:ci" in scan
    assert "--pkg-types os,library" in scan
    assert "--severity CRITICAL,HIGH" in scan
    assert "--exit-code 1" in scan
    assert "--ignore-unfixed" in scan
    assert "--output trivy-hive-image.txt" in scan
    assert "trivy-hive-image.txt" in evidence
    assert "if: always()" in evidence


def test_all_workflow_actions_are_immutably_pinned() -> None:
    for path in (WATCHER_PATH, CI_PATH, DAST_PATH):
        uses = re.findall(r"^\s*(?:-\s*)?uses:\s*([^\s#]+)", path.read_text(encoding="utf-8"), re.MULTILINE)
        assert uses
        for action in uses:
            assert re.search(r"@[0-9a-f]{40}$", action), action


def test_dast_checks_out_exact_revision_before_persisting_r2_evidence() -> None:
    text = DAST_PATH.read_text(encoding="utf-8")
    checkout = text.index("- name: Check out exact DAST workflow revision")
    zap = text.index("- name: Run OWASP ZAP full scan")
    persist = text.index("- name: Persist DAST evidence to hive-repositories R2")

    assert checkout < zap < persist
    assert "ref: ${{ github.sha }}" in text
    assert "persist-credentials: false" in text
    assert 'python3 .github/scripts/persist_ci_report_r2.py dast "$GITHUB_SHA" "$RUNNER_TEMP/dast-r2"' in text



def test_weekend_council_archives_validated_report_before_ready_gate() -> None:
    text = (ROOT / ".github/workflows/council.yml").read_text(encoding="utf-8")
    wait = text.index("- name: Wait for and validate final Council result")
    package = text.index("- name: Package validated Council report for R2")
    archive = text.index("- name: Archive completed Council report to hive-repositories R2")
    ready = text.index("- name: Require a ready Council verdict before advancing")

    assert wait < package < archive < ready
    assert "render_council_report.py council-final.json" in text
    assert 'persist_ci_report_r2.py council "$TARGET_SHA" "$RUNNER_TEMP/council-report"' in text
    assert "R2_EVIDENCE_PREFIX: ci-reports" in text
    assert "cp council-final.json \"$report_dir/council-final.json\"" in text
    assert "cp council-r2-evidence.json \"$report_dir/council-r2-evidence.json\"" in text
