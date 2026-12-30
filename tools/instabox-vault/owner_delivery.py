"""Off-by-default Koyeb private handoff; never a browser route."""

import asyncio
from dataclasses import dataclass
from functools import partial
import hashlib
import hmac
import os
import re
import time
from types import MappingProxyType

from browser_approval import BrowserPolicy, KID, ORIGIN, TOKEN_TEXT
from claim_client import ClaimDenied, build as check_claim_config, claim_verified
from custody_client import Custody, CustodyUnavailable, fields
from ingestion_claims import json_bytes
from owner_delivery_evidence import DeliveryEvidence, EvidenceDenied, ID, MetadataClient, OWNER, TOKEN, VerifiedProvenance, valid
from owner_release import ExportDenied, ReleaseConfig, release_browser_window
from vault import Denied, strict_json

ROUTE = b"/v1/owner-ciphertext-release"
JSON = b"application/json"
MAX_REQUEST = 128
MAX_CIPHERTEXT = 9 * 1024 * 1024
PUBLIC_KEY = re.compile(r"[a-f0-9]{64}")
ERROR = {400: b'{"status":"invalid_request"}', 401: b'{"status":"denied"}',
         404: b'{"status":"not_found"}', 429: b'{"status":"busy"}', 503: b'{"status":"unavailable"}'}


class Reject(Exception):
    def __init__(self, status):
        self.status = status


@dataclass(frozen=True, repr=False)
class ServiceConfig:
    caller: str
    config: ReleaseConfig
    policy: BrowserPolicy
    evidence: object
    provenance: object
    custody: object
    consume_claim: object


INBOUND_FLAG = "HIVE_VAULT_PRIVATE_OWNER_DELIVERY_ENABLED"
OUTBOUND_FLAG = "HIVE_VAULT_OUTBOUND_OWNER_DELIVERY_ENABLED"
INBOUND_CLIENT = "HIVE_VAULT_OWNER_DELIVERY_CALLER_TOKEN"
OUTBOUND_CLIENT = "HIVE_VAULT_OUTBOUND_RELAY_CLIENT_TOKEN"


def settings(env, mode="inbound"):
    if (mode not in ("inbound", "outbound") or os.geteuid() == 0
            or env.get(INBOUND_FLAG, "0") not in ("0", "1")
            or env.get(OUTBOUND_FLAG, "0") not in ("0", "1")
            or env.get(INBOUND_FLAG, "0") != ("1" if mode == "inbound" else "0")
            or env.get(OUTBOUND_FLAG, "0") != ("1" if mode == "outbound" else "0")):
        return None
    try:
        if env.get("HIVE_VAULT_EXPORT_CLAIMS_ENABLED") != "1":
            return None
        instance = env["HIVE_VAULT_INSTANCE"]
        actor = env["HIVE_VAULT_OWNER_ACTOR"]
        issuer = env["HIVE_VAULT_BROWSER_APPROVAL_ISSUER"]
        audience = env["HIVE_VAULT_BROWSER_APPROVAL_AUDIENCE"]
        origin = env["HIVE_VAULT_BROWSER_APPROVAL_ORIGIN"]
        kid = env["HIVE_VAULT_BROWSER_APPROVAL_KID"]
        public_key = env["HIVE_VAULT_BROWSER_APPROVAL_PUBLIC_KEY"]
        caller = env[INBOUND_CLIENT if mode == "inbound" else OUTBOUND_CLIENT]
        transport_token = env["HIVE_VAULT_TRANSPORT_CALLER_TOKEN"]
        claim_token = env["HIVE_VAULT_EXPORT_CALLER_TOKEN"]
        evidence_token = env["HIVE_VAULT_DELIVERY_EVIDENCE_TOKEN"]
        provenance_token = env["HIVE_VAULT_VERIFIED_PROVENANCE_TOKEN"]
        role_tokens = (caller, transport_token, claim_token, evidence_token, provenance_token,
                       env.get("HIVE_VAULT_CRYPTO_CALLER_TOKEN"), env.get("HIVE_VAULT_INGESTION_CLAIM_TOKEN"),
                       env.get(OUTBOUND_CLIENT if mode == "inbound" else INBOUND_CLIENT))
        provisioned_tokens = tuple(value for value in role_tokens if value is not None)
        if (not valid(ID, instance) or not valid(OWNER, actor) or not valid(TOKEN_TEXT, issuer)
                or not valid(TOKEN_TEXT, audience) or not valid(ORIGIN, origin)
                or not valid(KID, kid) or not valid(PUBLIC_KEY, public_key) or not valid(TOKEN, caller)
                or len(provisioned_tokens) != len(set(provisioned_tokens))):
            return None
        evidence = MetadataClient("delivery", env["HIVE_VAULT_DELIVERY_EVIDENCE_HOST"], evidence_token,
                                  env["HIVE_VAULT_DELIVERY_EVIDENCE_ACCESS_ID"],
                                  env["HIVE_VAULT_DELIVERY_EVIDENCE_ACCESS_SECRET"])
        provenance = MetadataClient("provenance", env["HIVE_VAULT_VERIFIED_PROVENANCE_HOST"], provenance_token,
                                    env["HIVE_VAULT_VERIFIED_PROVENANCE_ACCESS_ID"],
                                    env["HIVE_VAULT_VERIFIED_PROVENANCE_ACCESS_SECRET"])
        claim_env = MappingProxyType({
            "HIVE_VAULT_EXPORT_CLAIMS_ENABLED": "1", "HIVE_VAULT_ROLE": "export",
            "HIVE_VAULT_INSTANCE": instance, "HIVE_VAULT_EXPORT_CALLER_TOKEN": claim_token,
            **{key: env[key] for key in ("HIVE_VAULT_EXPORT_CLAIM_HOST", "HIVE_VAULT_EXPORT_ACCESS_CLIENT_ID",
                                        "HIVE_VAULT_EXPORT_ACCESS_CLIENT_SECRET")},
        })
        if (len({evidence.host, provenance.host, claim_env["HIVE_VAULT_EXPORT_CLAIM_HOST"]}) != 3
                or len({evidence.access_id, provenance.access_id, claim_env["HIVE_VAULT_EXPORT_ACCESS_CLIENT_ID"]}) != 3
                or len({evidence.access_secret, provenance.access_secret,
                        claim_env["HIVE_VAULT_EXPORT_ACCESS_CLIENT_SECRET"]}) != 3):
            return None
        # Reuse the claim client's validation without doing any I/O. This
        # fixture metadata cannot claim anything and is never transmitted.
        check_claim_config({"instance": instance, "action": "export-ciphertext", "version": 1,
                            "grant": "0" * 32, "object_id": "0" * 32, "sha256": "0" * 64,
                            "size_bytes": 1, "issued_at": 1, "expires_at": 2}, claim_env)
        return ServiceConfig(caller, ReleaseConfig(instance, actor, "", None, None),
                             BrowserPolicy(issuer, audience, origin, kid, bytes.fromhex(public_key)),
                             DeliveryEvidence(evidence, instance), VerifiedProvenance(provenance, instance),
                             Custody.from_env(env, transport_token, distinct=provisioned_tokens),
                             partial(claim_verified, env=claim_env))
    except (EvidenceDenied, CustodyUnavailable, ClaimDenied, OSError, ValueError, KeyError):
        return None


def request_length(scope, caller):
    if scope.get("raw_path") != ROUTE or scope.get("query_string") or scope.get("method") != "POST":
        raise Reject(404)
    headers = {}
    for field, value in scope.get("headers", []):
        if field in (b"transfer-encoding", b"content-encoding", b"range"):
            raise Reject(400)
        if field in (b"authorization", b"content-type", b"content-length"):
            if field in headers or len(value) > 128:
                raise Reject(400)
            headers[field] = value
    if not hmac.compare_digest(headers.get(b"authorization", b""), ("Bearer " + caller).encode("ascii")):
        raise Reject(401)
    size = headers.get(b"content-length", b"")
    if (headers.get(b"content-type") != JSON or not re.fullmatch(rb"[1-9][0-9]{0,2}", size)
            or int(size) > MAX_REQUEST):
        raise Reject(400)
    return int(size)


async def request_id(receive, length):
    data = bytearray()
    async with asyncio.timeout(5):
        while True:
            chunk = await receive()
            if chunk.get("type") != "http.request":
                raise Reject(400)
            block = chunk.get("body", b"")
            if type(block) is not bytes or len(data) + len(block) > length:
                raise Reject(400)
            data.extend(block)
            if not chunk.get("more_body"):
                break
    if len(data) != length:
        raise Reject(400)
    try:
        raw = bytes(data)
        doc = strict_json(raw)
        if (type(doc) is not dict or set(doc) != {"delivery_id"} or json_bytes(doc) != raw
                or not valid(ID, doc["delivery_id"])):
            raise Reject(400)
        return doc["delivery_id"]
    except (Denied, ValueError, TypeError, RecursionError):
        raise Reject(400) from None


async def response(send, status, blob=None, work=None):
    ciphertext = status == 200
    payload = blob if ciphertext else ERROR[status]
    headers = [(b"content-type", b"application/octet-stream" if ciphertext else JSON),
               (b"content-length", str(len(payload)).encode("ascii")),
               (b"cache-control", b"no-store, no-transform"), (b"pragma", b"no-cache"),
               (b"x-content-type-options", b"nosniff")]
    if ciphertext:
        # This asserts the grant was consumed, not that the caller received,
        # downloaded or persisted the entire opaque ciphertext.
        headers.extend([(b"x-vault-release-state", b"claim-consumed"),
                        (b"x-vault-sha256", hashlib.sha256(payload).hexdigest().encode("ascii"))])
    if ciphertext and work is not None and work.delivery is not None:
        # Internal trusted download gateway receives exact ledger identity;
        # this metadata never reaches the browser.
        headers.extend([(b"x-vault-boot-id", work.boot.encode("ascii")),
                        (b"x-vault-work-epoch-id", work.epoch.encode("ascii")),
                        (b"x-vault-work-id", work.work.encode("ascii"))])
    async with asyncio.timeout(12):
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": payload})


class PrivateOwnerDelivery:
    def __init__(self, config, clock=time.time, *, fence=None):
        self.config = config
        self.clock = clock
        self.fence = fence
        self.busy = False

    def process(self, delivery_id):
        cfg = self.config
        evidence = cfg.evidence.consume(delivery_id)
        obj, sha, size = fields(evidence.custody)
        if size > MAX_CIPHERTEXT:
            raise EvidenceDenied("Unavailable")

        def independent_provenance(object_id):
            # Only after proof verification; a separate protected producer
            # acceptance record, not an echo of the broker or signed permit.
            verified = cfg.provenance.read(object_id)
            if fields(verified) != (obj, sha, size):
                raise EvidenceDenied("Unavailable")
            return verified

        return release_browser_window(config=cfg.config, browser_policy=cfg.policy,
                                      owner_context=evidence.context, signed_permit=evidence.signed_permit,
                                      approval_jws=evidence.approval_proof, read_provenance=independent_provenance,
                                      restore_ciphertext=cfg.custody.restore, consume_claim=cfg.consume_claim,
                                      clock=self.clock)

    def finish_cancelled(self, task, work):
        if not task.cancelled():
            task.exception()
        self.busy = False
        if self.fence is not None:
            self.fence.settle(work)

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return
        if self.config is None:
            return await response(send, 404)
        try:
            length = request_length(scope, self.config.caller)
        except Reject as exc:
            return await response(send, exc.status)
        if self.busy:
            return await response(send, 429)
        self.busy = True
        work = None
        delivery_id = None
        try:
            # Parsing a strictly bounded identifier has no remote effect.
            # Selected owner protocol binds admission to it before consumption.
            if self.fence is not None and self.fence.owner_receipts:
                try:
                    delivery_id = await request_id(receive, length)
                except Reject as exc:
                    self.busy = False
                    return await response(send, exc.status)
                except (TimeoutError, OSError):
                    self.busy = False
                    return await response(send, 503)
            if self.fence is not None:
                work = await self.fence.admit_async("owner-inbound", delivery_id)
                if work is None:
                    self.busy = False
                    return await response(send, 503)
        except BaseException:
            self.busy = False
            raise
        terminal = "no_effect"
        task = None
        sending = False
        try:
            if delivery_id is None:
                delivery_id = await request_id(receive, length)
            terminal = None  # evidence/grant consumption may have remote effects
            task = asyncio.create_task(asyncio.to_thread(self.process, delivery_id))
            blob, window = await asyncio.shield(task)
            if not window.live(int(self.clock())):
                raise EvidenceDenied("Unavailable")
            # Do not catch a send failure and try to send the body again.
            sending = True
            await response(send, 200, blob, work)
            return
        except Reject as exc:
            status = exc.status
        except (ExportDenied, EvidenceDenied, CustodyUnavailable, TimeoutError, OSError):
            if sending:
                # Consumption and response start may already have occurred.
                return
            status = 503
        finally:
            if task is not None and not task.done():
                task.add_done_callback(lambda done: self.finish_cancelled(done, work))
            else:
                self.busy = False
                if self.fence is not None:
                    await self.fence.settle_async(work, terminal)
                    # Successful local send is not a durable browser receipt.
        await response(send, status)
