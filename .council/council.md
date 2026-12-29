# HIVE Final QA and Repository Council Prompt

## Purpose
Run the final evidence-led QA/Council pass for **HIVE** after its allocated weekend CI and private security phase. Judge the exact default-branch SHA and do not infer green status from older evidence.

## Required evidence
- Deterministic repository CI and `ci-gate` for the target SHA.
- CodeQL and the `Trivy, Gitleaks and actionlint` security gate.
- GitHub native auto-merge is the sole routine merge authority after exact-head admission; active rulesets and required checks remain authoritative.
- Socket Security/App behaviour is consistent with `socket.yml`.
- autofix.ci only mutates code when the repository exposes a safe native fixer.
- Kilo is invoked only for classified repository-repairable failures; lint/format/provider/deployment plumbing must not wake Kilo.
- No stale `.autonomy/repair-requests/` directory, stale repair carrier, duplicate repair PR or obsolete `autonomy:human-hold`.
- Exact-main CI dispatch must independently prove the isolated production-mode HTTP security contract and pinned OWASP ZAP full scan. Both named steps and nonexpired exact-run artifacts must pass; a skipped scan is not evidence.
- Retire direct public-origin DAST only after the separate live SAGE cutover record proves authenticated UI/caller traffic, former origin denial and preserved public edge/UI DAST. Report obsolete public-origin DAST as DAST_DISABLED when disabled; never describe the fixture as live network acceptance.
- Exact deployment verification through Koyeb production deployment watch.

## Required report
Return target identity, CI, security, dependency automation, repair ledger, merge evidence, deployment/readiness evidence, DAST state, remaining risks and one disposition: `READY_FOR_COUNCIL_ACCEPTANCE`, `HUMAN_HOLD`, or `NOT_READY`.

Never weaken checks, dismiss security findings, create cosmetic PRs or treat model text as proof.
