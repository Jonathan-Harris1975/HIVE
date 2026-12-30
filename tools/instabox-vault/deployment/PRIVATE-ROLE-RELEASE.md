# Private Vault role image release (no runtime activation)

The manual `Build verified private Vault role images` workflow is separate
from the ordinary HIVE image publisher and the local OCI rehearsal. It uses
the existing protected `hive-private-registry` environment and registry push
credential, not any new GitHub permission, runtime key, provider token or
deployment credential. It must not be dispatched until owner review confirms
the existing GitLab project is still private and the two registry paths
inherit that access restriction, existing storage allowance is adequate and
the exact protected current main SHA is approved for publication.

It requires successful exact-main CI, CodeQL, Security and repository quality,
Item 6 hardening, Private vault package and synthetic contracts, and Private
GnuPG runner tests on that exact SHA. A protected main push or authenticated
owner / GitHub Actions bot dispatch may supply the matching workflow evidence.
The two Vault-specific fixture workflows also accept explicit protected-main
dispatches with the exact `source_sha` input. They do not publish or deploy.
Evidence binds each fixed workflow ID and file, same repository identity,
SHA and main branch, trusted dispatch actor and triggering actor, latest
run/attempt across both events, and successful executed gate jobs. A missing,
skipped, wrong-identity or failed latest gate is not eligible. All selected
gate attempts are rechecked immediately before registry login; a changed
attempt requires a fresh reviewed publication. Do not substitute evidence
from another revision or a pull request.

| Role registry path under `hive-runtime` | Docker target |
| --- | --- |
| `vault-crypto` | `crypto-service-bootstrap` |
| `vault-transport` | `transport` |

The build context is the exact archived Vault source tree only, with an
isolated Docker configuration, Linux amd64, pinned dependencies and role /
revision labels. Both images must pass local configuration checks, the
existing HIGH/CRITICAL security scan and no-secret isolated fixture checks
before registry access. Crypto must refuse to start without bootstrap
material. Transport must report unready with no configuration. Neither test
verifies runtime key custody or authenticated private network reachability.

A unique source/run/attempt tag is a transport mechanism, not deployment
authority. The workflow independently pulls both immutable manifest digests,
checks each expected role, image configuration and revision, and rejects
anonymous manifest access. Only a successful pair produces a combined
metadata-only receipt. A partial upload is not a release receipt and does not
authorise use of either image. Never replay a failed publication automatically,
publish to a public repository, upload image archives or store runtime secrets
in CI. Retention or deletion is a separate reviewed registry operation.

## Separate runtime acceptance

Publication does not modify Koyeb, SAGE, MAST, HIVE-UI or private Vault flags.
Before selecting either image for an existing private service, independently
compare the exact registry digest and target/role with the live Koyeb
service identity. Existing Git-based run commands and bootstrap arguments
must be reviewed: image entrypoints differ from a general HIVE image or a
Koyeb Git build. Do not retain an incompatible command override, relax
non-root UID 10001, substitute the one-shot crypto target, or assume a green
local fixture proves runtime compatibility.

Separate approved prebuilt-image acceptance must establish the exact image
readback, existing approved region/instance/network/cost, no public ingress,
runtime-only role-specific secret references, ephemeral no-swap tmpfs
bootstrap/key custody, transport staging directory ownership, distinct
lifecycle credentials, private pair proof and admission/drain receipts. No
actual file, release, GnuPG key, provider spend, wake or pause is permitted
by this publication workflow. A verified combined image receipt alone is not
a production-ready Vault.
