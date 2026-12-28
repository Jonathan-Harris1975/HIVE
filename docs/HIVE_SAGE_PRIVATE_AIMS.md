# Staged HIVE-to-AIMS private dependency

This change is opt-in; no deployment or service topology is assumed. Once
an eligible HIVE instance and AIMS are verified on the same native Koyeb
mesh, set AIMS_PRIVATE_MESH=true, AIMS_BASE_URL to the provisioned
http://aims.<app>.internal:3000 origin, and AIMS_HEALTH_URL to its /livez.
AIMS_OPERATIONAL_HEALTH_URL must be the same origin's /readyz or /ops/health
(exact live contract). The selector rejects conflicting public overrides.
Do not weaken global HTTP validation, TLS verification, or host checking.
Use separate existing AIMS application bearer. The restricted workspace
remains inactive and does not permit processing.

Prove private DNS/connection, liveness and authenticated operational health,
then the exact authenticated inactive-policy GET
/ops/restricted-workspace/capability. Repeat after HIVE cold wake and a
normal deployment. No credential redirects or public fallback. Preserve the
current public AIMS route and checks until its own independent SAGE cutover;
remove only with equivalent security coverage. AIMS remains operational 24/7
and production does not depend on HIVE.

HIVE ingress itself uses the separate SAGE policy-owner service binding
in HIVE-UI; verify that exact private HIVE hostname is allowed by HIVE's
TrustedHostMiddleware, never broaden ALLOWED_HOSTS. Separate direct-origin
DAST remains until end-to-end signed-in login, private callers, security
checks and old-origin denial are proven.
