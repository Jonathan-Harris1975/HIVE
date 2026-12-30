# HIVE private SAGE ingress and security acceptance

This change is a cutover-only candidate. Keep the direct Koyeb origin, public
DAST and current rollback configuration until **all** the live acceptance
conditions below have been independently demonstrated and an exact revision is
admitted. The isolated CI fixture does not certify live ingress.

## Replacement evidence

The existing weekly CI dispatch builds the production runtime and runs an
isolated production-mode HTTP security contract against its actual API. The
fixture has no host port, no external network, disposable separate admin/ops/
compression credentials, no provider keys and no persistent production data.
The pinned OWASP ZAP full scanner shares only the same isolated network
namespace. It cannot reach production and is not provided any bearer token.
A failed scan or missing report fails the job. The exact CI dispatch and its
nonexpired HTTP and ZAP artifacts are mandatory inputs to Repository Council.
Public HIVE-UI and exposed SAGE edge routes retain their independently managed
public-facing security coverage. CodeQL, Trivy, Gitleaks, actionlint, ordinary
CI and trusted maintenance remain unchanged.

## Mandatory live cutover evidence (separate from CI)

- All three HIVE runtime services healthy on exact serving releases; private
  crypto/transport have no public ingress. Verify owner-approved live retrieval
  independently, with no real file in test logs or local download.
- SAGE service binding with the exact production ingress identity and hostname
  reaches HIVE over trusted TLS; reject anonymous/wrong token, redirects and
  disallowed method/route. Confirm authenticated read access, owner UI login,
  cold wake/session handling and a representative permitted operation through
  the actual user-facing UI. No direct-origin fallback.
- MAST/AIMS/RAMS and other callers actually use private routes; AIMS production
  compression no longer calls HIVE. Preserve ordinary scheduled jobs; do not
  replay a previous job to manufacture evidence.
- GitHub's read-only monthly governance inspector/preflight/verification use
  an approved private receipt or narrowly authenticated edge route. Verify a
  current read and preserve governance reporting; do not silently turn this
  evidence off or run the governance job again.
- Remove only HIVE's obsolete direct public Koyeb route. Verify external
  denial from outside the private network, and private UI/caller continuity
  afterward. Keep public HIVE-UI and edge API/webhook scanning; retain rollback
  details and exact before/after receipts.

Only once those cutover gates and the source admission pass, disable direct
HIVE public-origin DAST in its GitHub Koyeb configuration and confirm the
monthly public-origin dispatch no longer exists. Keep the historic DAST
workflow and reports; the manual workflow remains variable-gated, and no
public scan may be dispatched as part of this migration. Verify the first
exact-main CI dispatch produces both isolated HTTP and ZAP evidence. A missing
or skipped report is not a green result.
