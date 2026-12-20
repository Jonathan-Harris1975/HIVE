#!/bin/bash
# Runner-local image rehearsals only: no release, upload, registry login or push.
set -euo pipefail
umask 077

root="$(git -C "$(dirname -- "$0")" rev-parse --show-toplevel)"
revision="${1:-}"
[[ $# == 1 && "$revision" =~ ^[0-9a-f]{40}$ ]]
[[ "$(git -C "$root" rev-parse HEAD)" == "$revision" ]]
source_tree="$(git -C "$root" rev-parse "$revision:tools/instabox-vault")"
[[ "$source_tree" =~ ^[0-9a-f]{40}$ ]]

scratch="$(mktemp -d "${RUNNER_TEMP:-/tmp}/hive-vault-oci.XXXXXXXX")"
mkdir -m 700 "$scratch/docker" "$scratch/context"
builder="hive-vault-oci-${scratch##*.}"
docker_local() {
    # Do not inherit the workflow token, provider/cloud variables, SSH agent,
    # default Docker config, or build-related environment from the runner.
    env -i PATH=/usr/bin:/bin:/usr/local/bin HOME="$scratch" DOCKER_CONFIG="$scratch/docker" docker "$@"
}
cleanup() {
    docker_local buildx rm "$builder" >/dev/null 2>&1 || true
    rm -rf -- "$scratch"
}
trap cleanup EXIT
git -C "$root" archive --format=tar "$revision:tools/instabox-vault" | tar -xf - -C "$scratch/context"

builder_name=docker.io/moby/buildkit
builder_sha="$(docker_local buildx imagetools inspect "$builder_name:v0.27.1" --format '{{.Manifest.Digest}}')"
[[ "$builder_sha" =~ ^sha256:[0-9a-f]{64}$ ]]
docker_local buildx create --name "$builder" --driver docker-container \
    --driver-opt "image=$builder_name@$builder_sha" >/dev/null

for target in crypto-service-bootstrap transport; do
    archive="$scratch/$target.oci.tar"
    # Only the Git tree archive is provided. No --secret, --ssh, build argument,
    # cache export, workload service variable, registry login or push.
    # The localhost-only name supplies BuildKit the in-toto subject; the exporter remains local.
    docker_local buildx build --builder "$builder" --platform linux/amd64 --target "$target" \
        --provenance=mode=min --label "org.opencontainers.image.revision=$revision" \
        --label "org.opencontainers.image.source=https://github.com/Jonathan-Harris1975/HIVE" \
        --label "org.hive.private-vault.role=$target" \
        --output "type=oci,name=localhost/hive-vault-$target:$revision,dest=$archive" "$scratch/context"
    python3 -I -B "$root/tools/instabox-vault/deployment/verify_oci_rehearsal.py" "$archive" "$target" "$revision" \
        >> "$scratch/receipt.jsonl"
done

printf 'Runner-local only; no registry image or signed/published attestation.\n'
printf 'BuildKit %s; exact vault source tree %s\n' "$builder_sha" "$source_tree"
cat "$scratch/receipt.jsonl"
if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
    {
        printf '%s\n' '### Private OCI rehearsal (no publication)' \
            "BuildKit: $builder_sha; reviewed vault source tree: $source_tree." \
            'These are local OCI digests, not confirmed registry pulls or signed attestations.' \
            '```json'
        cat "$scratch/receipt.jsonl"
        printf '%s\n' '```'
    } >> "$GITHUB_STEP_SUMMARY"
fi
