# Restricted workspace: inactive status bridge

HIVE-UI may read `GET /v1/system/restricted-workspace/capability` through its existing authenticated HIVE gateway. This route is a **status read only** and cannot record an operator, issue a grant, accept or forward a file, run any processing, or authorize rollout. The gateway's shared admin bearer is not evidence of a named operator. There is no change to ordinary chat or to ecosystem model routing.

In non-development environments HIVE reads the exact configured AIMS HTTPS origin's `GET /ops/restricted-workspace/capability` using the existing service bearer. There is no ambient proxy, redirect, retry, or request input forwarded to AIMS. Only an exact inactive policy response is recognized. No downstream payload, error body, connection details or credentials are forwarded. There is no cache or durable write. A timeout, missing config, incorrect status, or unknown or active upstream policy all return disabled; no downstream response can enable this route.

```json
{"schema":"restricted-workspace/v1","enabled":false,"mode":"off","reason":"processor_unverified"}
```

If that statement cannot be verified, HIVE returns the same inactive shape with `reason: "policy_unavailable"`. Local and test environments do not contact AIMS even if a service key is configured. HIVE will not treat an active-looking response or a change of schema as approval; any future activation and owner-specific authority require a separate scoped implementation and verification.

A valid production capability read emits one `restricted_workspace_policy outcome=…` line in HIVE's existing runtime log. This operator-only log uses fixed classes: `config_missing`, `origin_rejected`, `upstream_timeout`, `upstream_transport_error`, `upstream_auth_denied`, `upstream_rate_limited`, `unexpected_status`, `unexpected_headers`, `unexpected_body`, or `verified`. It contains no payloads, credentials, URLs, error details, or per-request identity. The public shape is unchanged; `verified` confirms disabled AIMS policy, never workspace availability. Authentication failures, invalid input and development shortcuts are not instrumented by this event.
