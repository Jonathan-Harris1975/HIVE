# HIVE GitHub owner decision custody: remaining parity gate

The SAGE GitHub read transport is read-only. It does not call GitHub's
`/user` endpoint, receive an owner OAuth token or submit an approval,
review, comment, merge or workflow dispatch. Selecting it forces
`_write_scope` to read-only and denies the existing decision endpoint
before any external owner credential is sent. It does not remove the
existing durable approval observations.

## Why the read identity cannot be reused

The existing HIVE decision endpoint receives an opaque
`X-Hive-GitHub-Owner-Token` for the current authenticated admin request.
The existing implementation proves the GitHub actor with `GET /user`,
matches that login to the configured owner and exact governed repository,
and binds the decision to a full current head/base, policy version, saved
review snapshot, owner note, idempotency key and durable D1 claim.
For an owner-authored PR, the protected repository expects the exact
owner-authored approval command. For other PRs the receipt must be the
owner's exact-commit review. It verifies the returned GitHub actor and
decision, and holds ambiguous submissions for reconciliation.

A scoped read token cannot submit those actions. A GitHub App installation
identity is not the human owner and must not be represented as one.
Forwarding the opaque owner token through a newly public gateway is not
established equivalent custody. Nothing in this candidate introduces token
storage, a new OAuth grant, a device credential or a generic owner proxy.

## Required separate contract and acceptance

1. Independently verify the existing HIVE-UI login-bound owner session and
   where its GitHub user token is held. The owner must not store a new
   credential on a device. The current session must be authenticated when
   the decision is made. If there is no server-only owner token custody,
   leave the route closed until an equivalent approved identity path exists.
2. Authorize exactly one decision on an exact governed repository/PR,
   head, base, policy, review snapshot, owner note and idempotency key.
   Bind a short-lived, one-use server-side authorization to the active
   login and current durable D1 claim. The read provider identity remains
   separate. Reject stale, unsigned, forged, reused and cross-repository
   requests. No generic token forwarding endpoint.
3. The scoped private owner actor may consume only that authorization.
   Revalidate the D1 pending claim, exact PR tips, high-risk label, protected
   policy/evidence and actual GitHub owner identity immediately before the
   one permitted external submission. The server actor's actual token must
   stay in its existing authorized custody, never be copied to a device,
   persisted in a decision receipt, or exposed through gateway/Worker
   request logs.
4. Atomically reserve that single submission before acting. Return only an
   exact GitHub receipt with actual owner login, review ID, exact commit,
   decision/state or exact self-authored command. If submission or receipt
   is uncertain, do not retry; retain and reconcile the durable claim
   using the read-only GitHub path.
5. Independently verify signed-out denial, owner identity, scope and
   replay denial, exact SHA/policy rejection, log/credential non-disclosure,
   unchanged repository protection and actual native receipt on a separately
   authorized benign target. Never use a bot review to stand in for the
   owner, disable checks or force a protected merge.

Only after that distinct exact-source and live-custody acceptance can
owner decisions move to SAGE without weakening existing governance.
