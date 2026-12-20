# Private vault OCI rehearsal, not a release

This repository can validate distinct `crypto-service-bootstrap` and
`transport` OCI archives on the standard GitHub-hosted runner. The manual
workflow is off unless the repository opt-in variable is explicitly set
by an authorised maintainer. A dispatch must come from the repository
owner, on protected `main`, with the exact main SHA presented for review.
The same digest verifier is exercised with fixtures and real locally built
archives by private-vault package CI. PR builds are fixtures, not releases.

The build context is the exact checked-out Git tree under
`tools/instabox-vault`. Its Docker command has no persisted checkout
credentials or ambient Docker/SSH/cloud/workload environment, secret
mounts, runtime key, registry login/write, cache export, upload, OIDC
or artifact-signing permission. The GitHub runner and reviewed BuildKit
remain the build trust boundary. The selected official BuildKit version
is resolved to and started by the reported digest; there is no mutable
builder reference during the build. Existing Debian security packages
can change between builds. Compare actual resulting digests, not repeat
a source build and assume byte-for-byte equality.

The archives and build container are removed after the job. The public
repository's Actions log/summary lists a reviewed revision, source-tree
hash, BuildKit digest and per-role index, runnable manifest and BuildKit
provenance statement digests. This data is **public metadata only**:
no archive or signed attestation is uploaded. The attached local
in-toto/SLSA statement ties to the exact manifest subject but is **not
an independently signed or published attestation** and proves no Koyeb
pull. An OCI layout wrapper index is not automatically a registry
digest. If a registry later ingests it, verify the registry-confirmed
index and Linux amd64 manifest independently.

## Separate future actions, not performed by this workflow

1. After protected source plus package and security checks are green,
   explicitly authorise the destination registry and every image's
   visibility. Never publish a public package merely because the
   source is public. Public GHCR artefacts are anonymously pullable
   and disclose compiled image contents and metadata. A private GHCR
   pull needs a separately scoped registry credential and package access
   (no vault, Cloudflare, owner, or InstaBox credential). Current GHCR
   storage/bandwidth is free under GitHub's published policy; reconfirm
   fees and retention before changing use.
2. Add a separately reviewed release job scoped to one protected main
   SHA; GitHub job-only `GITHUB_TOKEN` may publish the authorised package.
   Give `packages: write` only to that approved release job; grant
   `attestations: write` plus OIDC only if the owner authorises published
   signed attestations in their actual transparency/visibility scope.
   Have the consumer verify expected source/workflow and signature on the
   actual resulting digest, not a tag. Rehearsal grants none of these
   permissions. Never make a deployed workload key available to CI,
   even if the release job could otherwise read encrypted secrets.
3. Test prebuilt **digest** acceptance and observed digest readback in
   Koyeb with no runtime material. Use an authorised synthetic-only,
   isolated canary or the already approved private slot during an
   approved maintenance window; no additional spend, public routes,
   broad credentials or replacement of a working service. If the
   provider refuses or hides the exact digest, stop. Do not use a
   mutable tag, private-to-public workaround, or a Git-backed build
   with secret references. Match released crypto and transport
   attestations and service targets independently.
4. After the above, test runtime-only *dummy* GnuPG material supplied
   directly through the provider's protected runtime configuration on
   the exact prebuilt crypto image; transport receives none of it.
   Keep real inputs/deliveries and production switches off. Compare
   readiness and exact dummy seal/restore/decrypt before and after a
   fresh instance replacement, observe no fallback and no copied
   inputs, restart-safe key loading, good pins, and the previously
   approved trust/retention boundaries. Pass only result booleans or
   exact disposable-ciphertext digests to logs. That does not by
   itself approve provider RAM snapshots or back up a primary key.

References: [Docker OCI attestation storage](https://docs.docker.com/build/metadata/attestations/attestation-storage/),
[GHCR authorization](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry),
[GitHub pricing](https://docs.github.com/en/billing/concepts/product-billing/github-packages),
[Koyeb prebuilt images](https://www.koyeb.com/docs/build-and-deploy/prebuilt-docker-images).
