# Private InstaBox transport service (not activated by this repository)

This image is only a ciphertext custodian for one authenticated private GnuPG
worker. It does not approve any exports, read private keys, decrypt, send a file
to an operator or device, invoke a model, or expose HIVE Chat integration.

## Container and prerequisites

* Use a separate, non-root, single-replica Koyeb private Web Service, with
  no public domain, route, or default public ingress. Do not assume the Koyeb
  Worker service type offers HTTP ingress over the mesh; the Koyeb Services
  reference describes that type as not exposed on either network. Restrict service access to the approved
  GnuPG workload over verified encrypted private mesh. An HTTP bearer is **not**
  a substitute for verifying that network boundary; do not deploy if public or
  unexpected direct reachability has not been ruled out. Do not enable egress
  traffic other than what the pinned official InstaBox CLI requires. This
  module does not provision or enforce the provider network.
* Independently provision the pinned and checksum-verified InstaBox CLI at the
  path declared in `instabox_transport.py`. Keep tool files immutable and owned
  by the container image owner rather than the application user.
* Provide separate runtime-owned, non-symlink 0700 directories:
  `HIVE_VAULT_TRANSPORT_SERVICE_SPOOL` (bounded ephemeral filesystem for
  per-request ciphertext staging) and `HIVE_INSTABOX_TRANSPORT_HOME` (CLI
  state). They cannot be parent/child or equal. Set exact
  `HIVE_INSTABOX_MACHINE` to the authorized ciphertext-only machine ID.
* Explicitly enable `HIVE_INSTABOX_TRANSPORT_ENABLED=1` **only after**
  configuration and isolation review. Inject `INSTABOX_API_KEY` from the
  isolated transfer worker's private secret store; never reuse an owner,
  workspace-admin, or chat key. The narrowest documented InstaBox file-access
  scope still authorises broader workspace actions. Verify that the key's
  workspace contains only this vault workload before granting it.
* Inject a unique, high-entropy opaque base64url `HIVE_VAULT_TRANSPORT_CALLER_TOKEN`
  into only this service and the GnuPG-calling supervisor (43–86 characters).
  Do not expose this token to operators or the browser. Set it alongside the
  authority pin and custody class in the caller configuration rather than
  taking a destination or request token from a user file. Rotate through
  controlled restart without accidentally widening audience.
* Mount **no** operator-approval, GnuPG secret ring, plaintext, or Koyeb
  account credential into this service. No shared filesystem or runner UID
  with HIVE Chat or the crypto worker. Disable access/request payload logging.
* Launch the repo-pinned Uvicorn version in the directory containing the
  module and existing adapter. One worker process is required for the
  single-operation bound:

```sh
python -m uvicorn transport_service:app --host 0.0.0.0 --port 8000 \
  --http h11 --h11-max-incomplete-event-size 8192 --workers 1 --ws none \
  --no-proxy-headers --no-access-log --limit-concurrency 8 --timeout-keep-alive 2
```

Binding is to the container network only; configure the Koyeb private port
separately, without mapping it to any public route. `GET /readyz` only confirms
the active process has the required local configuration (or returns 503);
it does not call the provider, prove authentication, or imply safe acceptance.

## Fixed machine-to-machine contract

Caller computes the receipt at seal time and retains it in a trusted durable
workflow record outside this worker. The service never establishes provenance
from an arbitrary upload. Caller checks the exact receipt and response bytes
again before use. Both requests carry `Authorization: Bearer <private-token>`,
`X-Vault-Sha256` (lowercase 64 hex) and `X-Vault-Size` (positive decimal).
Use the exact lowercase 32-hex object ID from the seal receipt:

* `PUT /v1/objects/<object-id>` with `Content-Type: application/octet-stream`,
  exact `Content-Length` equal to the declared size, and OpenPGP ciphertext
  body. Response is the exact receipt plus `"status":"stored"`. A request
  that repeats an identical object can succeed idempotently; a different
  payload cannot replace the existing ID.
* `POST /v1/objects/<object-id>/restore` with no body, content type, query,
  or Range. Returns verified ciphertext bytes to the authenticated GnuPG
  worker only. Response is an exact length plus `X-Vault-Sha256`; no browser
  download response headers. The caller verifies both length and digest
  against trusted custody metadata, not against a response-provided value
  alone.

Both operations fail closed on mismatched receipts, disabled configuration,
disconnection, deadline, or provider error. The adapter uses pinned machine,
fixed remote location, exact commands, 33 MiB maximum, per-request staging,
a single active operation, and no retry within the HTTP service. On uncertain
store results, reconcile the exact object ID and digest before advancing any
job. Never allocate a new object just because the response was lost. A
plaintext-looking input is rejected; the packet-header check is only a format
guard, not a cryptographic guarantee. Before any end-to-end acceptance,
verify machine identity, fixed private network, separately provisioned
credentials and the complete dummy vault round trip.

`python -B -m unittest -v test_transport_service` tests the service offline
with a provider fixture. This cannot establish live CLI semantics or provider
configuration. No scheduled automation, HTTP user exports, credentials, or
deployment resources are created by these tests.
