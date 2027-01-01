#!/bin/bash
# Read-only exact-source Actions evidence. Never dispatch or mutate a workflow.
set -euo pipefail
revision="$1"
output="$2"
[[ $# == 2 && "$revision" =~ ^[a-f0-9]{40}$ ]]
test "$GITHUB_REPOSITORY" = Jonathan-Harris1975/HIVE
test "$(gh api --method GET "/repos/$GITHUB_REPOSITORY/git/ref/heads/main" --jq .object.sha)" = "$revision"
mkdir -m 0700 "$output"
for event in push workflow_dispatch; do
    gh api --method GET "/repos/$GITHUB_REPOSITORY/actions/runs" \
        -f head_sha="$revision" -f event="$event" -f per_page=100 > "$output/$event.json"
done
jq -n --slurpfile push "$output/push.json" --slurpfile dispatch "$output/workflow_dispatch.json" \
    '{push: $push[0], workflow_dispatch: $dispatch[0]}' > "$output/events.json"
verifier="$(dirname "$0")/verify_private_hive_image_evidence.py"
python3 -B "$verifier" gates "$revision" < "$output/events.json" > "$output/selected.json"
while IFS=$'\t' read -r run_id attempt; do
    [[ "$run_id" =~ ^[1-9][0-9]*$ && "$attempt" =~ ^[1-9][0-9]*$ ]]
    gh api --method GET "/repos/$GITHUB_REPOSITORY/actions/runs/$run_id/attempts/$attempt/jobs" \
        -f per_page=100 > "$output/$run_id-$attempt.json"
done < <(jq -r '.[] | [.id,.attempt] | @tsv' "$output/selected.json")
python3 -B "$verifier" jobs "$revision" "$output" < "$output/selected.json"
