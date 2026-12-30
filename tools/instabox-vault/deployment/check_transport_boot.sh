#!/usr/bin/env bash
# Synthetic configured private-role boot; never call any external provider.
set -euo pipefail
image="${1:?immutable transport test image required}"
caller="$(printf 'a%.0s' {1..64})"
lifecycle="$(printf 'b%.0s' {1..64})"
work="$(printf 'c%.0s' {1..64})"
handle="$(docker run --detach --network none --read-only \
  -e HIVE_INSTABOX_TRANSPORT_ENABLED=1 \
  -e "HIVE_VAULT_TRANSPORT_CALLER_TOKEN=$caller" \
  -e INSTABOX_API_KEY=ibk_fixtureonly_not_a_real_credential \
  -e HIVE_INSTABOX_MACHINE=m_fixturemachine12345 \
  -e HIVE_VAULT_LIFECYCLE_ENABLED=1 \
  -e "HIVE_VAULT_LIFECYCLE_TOKEN=$lifecycle" \
  -e HIVE_VAULT_WORK_CUSTODY_ENABLED=1 \
  -e "HIVE_VAULT_WORK_CUSTODY_TOKEN=$work" "$image")"
trap 'docker rm -f "$handle" >/dev/null 2>&1 || true' EXIT
for _ in {1..10}; do
  if docker exec "$handle" python -I -B -c '
import http.client, json, os, pathlib, stat
def get(path, token=None):
    connection = http.client.HTTPConnection("127.0.0.1", 8000, timeout=1)
    headers = {"Authorization": "Bearer " + token} if token else {}
    connection.request("GET", path, headers=headers)
    response = connection.getresponse()
    status, body = response.status, response.read()
    connection.close()
    return status, json.loads(body)
for name in ("spool", "state"):
    path = pathlib.Path("/var/lib/vault-transport") / name
    info = path.lstat()
    assert path.resolve() == path and stat.S_ISDIR(info.st_mode)
    assert info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700
assert os.geteuid() != 0
assert get("/readyz") == (200, {"configured": True})
status, body = get("/admin/lifecycle", os.environ["HIVE_VAULT_LIFECYCLE_TOKEN"])
assert status == 200 and body["service"] == "vault-transport"
assert body["configured"] is True and body["admission"] == "closed" and body["active"] == 0
assert body["phase"] == "boot_closed" and body["provider_pause_safe"] is False
assert get("/admin/lifecycle")[0] == 401
assert get("/admin/lifecycle", os.environ["HIVE_VAULT_TRANSPORT_CALLER_TOKEN"])[0] == 401
' 2>/dev/null; then
    echo 'Configured transport role boot verified closed with private directories.'
    exit 0
  fi
  sleep 1
done
echo 'Configured transport boot or negative controls failed' >&2
exit 1
