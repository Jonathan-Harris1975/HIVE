"""Private, fixed-origin broker evidence and independent custody provenance."""

from contextlib import closing
from dataclasses import dataclass
import http.client
import re
import ssl
import time

from browser_approval import BrowserOwnerContext, checked_segment, InvalidApproval, MAX_PROOF
from custody_client import fields, CustodyUnavailable
from ingestion_claims import json_bytes
from vault import strict_json, Denied

ID = re.compile(r"[0-9a-f]{32}")
OWNER = re.compile(r"[1-9][0-9]{0,15}")
HOST_SUFFIX = r"\.[a-z0-9][a-z0-9-]{0,62}\.[a-z]{2,24}"
HOSTS = {"delivery": re.compile(r"hive-vault-delivery-evidence" + HOST_SUFFIX),
         "provenance": re.compile(r"hive-vault-provenance" + HOST_SUFFIX)}
PATHS = {"delivery": "/v1/owner-delivery-evidence/consume",
         "provenance": "/v1/verified-ciphertext-provenance"}
ACCESS_ID = re.compile(r"[0-9a-f]{32}\.access")
ACCESS_SECRET = re.compile(r"[0-9a-f]{64}")
TOKEN = re.compile(r"[A-Za-z0-9_-]{43,86}")
EXPECTED = {"delivery_id", "manifest_b64", "approval_proof", "context", "custody"}
TIMEOUT = 8.0


class EvidenceDenied(Exception):
    pass


def denied():
    raise EvidenceDenied("Private delivery evidence unavailable or denied")


def valid(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def shape(document, keys):
    if type(document) is not dict or set(document) != keys:
        denied()
    return document


@dataclass(frozen=True, repr=False)
class Record:
    context: BrowserOwnerContext
    signed_permit: bytes
    approval_proof: str
    custody: dict


def exchange(host, path, bearer, access_id, access_secret, payload, limit, connect=http.client.HTTPSConnection):
    # TLS is pinned to the configured host (public CA validation), default
    # port, no proxy and no relative/absolute redirect handling.
    deadline = time.monotonic() + TIMEOUT
    with closing(connect(host, 443, timeout=TIMEOUT, context=ssl.create_default_context())) as conn:
        conn.connect()
        stream = conn.sock

        def bound():
            remain = deadline - time.monotonic()
            if stream is None or remain <= 0:
                denied()
            stream.settimeout(remain)

        bound()
        conn.request("POST", path, body=payload, headers={
            "Authorization": "Bearer " + bearer, "CF-Access-Client-Id": access_id,
            "CF-Access-Client-Secret": access_secret, "Content-Type": "application/json",
            "Content-Length": str(len(payload)), "Accept": "application/json",
            "Accept-Encoding": "identity", "Connection": "close",
        })
        bound()
        response = conn.getresponse()
        try:
            headers = response.headers
            sizes = headers.get_all("Content-Length", [])
            if (response.status != 200 or headers.get_all("Content-Type", []) != ["application/json"]
                    or headers.get_all("Cache-Control", []) != ["no-store"]
                    or headers.get_all("Transfer-Encoding", []) or headers.get_all("Content-Encoding", [])
                    or len(sizes) != 1 or not re.fullmatch(r"[1-9][0-9]{0,3}", sizes[0])
                    or int(sizes[0]) > limit):
                denied()
            wanted = int(sizes[0])
            raw = bytearray()
            while len(raw) < wanted:
                bound()
                partial = response.read1(wanted - len(raw))
                if not partial:
                    denied()
                raw.extend(partial)
            if time.monotonic() > deadline:
                denied()
            return bytes(raw)
        finally:
            response.close()


class MetadataClient:
    def __init__(self, role, host, bearer, access_id, access_secret, *, fetch=exchange):
        if (role not in HOSTS or not valid(HOSTS[role], host)
                or not valid(TOKEN, bearer) or not valid(ACCESS_ID, access_id)
                or not valid(ACCESS_SECRET, access_secret)):
            denied()
        self.role = role
        self.host = host
        self.bearer = bearer
        self.access_id = access_id
        self.access_secret = access_secret
        self.fetch = fetch

    def request(self, arguments):
        try:
            limit = 8192 if self.role == "delivery" else 512
            raw = self.fetch(self.host, PATHS[self.role], self.bearer, self.access_id,
                             self.access_secret, json_bytes(arguments), limit)
            if type(raw) is not bytes or not 0 < len(raw) <= limit:
                denied()
            decoded = strict_json(raw)
            if json_bytes(decoded) != raw:
                denied()
            return decoded
        except (Denied, ValueError, TypeError, RecursionError, OSError, http.client.HTTPException):
            denied()


class DeliveryEvidence:
    def __init__(self, client, instance):
        if client.role != "delivery" or not valid(ID, instance):
            denied()
        self.client = client
        self.instance = instance

    def consume(self, delivery_id):
        # The separately authenticated broker must consume this server-only
        # record atomically, not simply expose a read or browser session.
        if not valid(ID, delivery_id):
            denied()
        try:
            record = shape(self.client.request({"delivery_id": delivery_id, "instance": self.instance}), EXPECTED)
            context = shape(record["context"], {"actor", "origin", "nonce", "verified_at"})
            custody = dict(shape(record["custody"], {"instance", "object_id", "sha256", "size_bytes"}))
            if (record["delivery_id"] != delivery_id or custody.pop("instance") != self.instance
                    or not valid(OWNER, context["actor"]) or type(context["origin"]) is not str
                    or type(context["nonce"]) is not str or type(context["verified_at"]) is not int
                    or type(record["manifest_b64"]) is not str or not record["manifest_b64"].isascii()
                    or type(record["approval_proof"]) is not str or not record["approval_proof"].isascii()
                    or not 0 < len(record["approval_proof"]) <= MAX_PROOF):
                denied()
            fields(custody)
            exact_manifest = checked_segment(record["manifest_b64"].encode("ascii"), 2731)
            if not 0 < len(exact_manifest) <= 2048:
                denied()
            return Record(BrowserOwnerContext(**context), exact_manifest,
                          record["approval_proof"], custody)
        except (InvalidApproval, CustodyUnavailable):
            denied()


class VerifiedProvenance:
    def __init__(self, client, instance):
        if client.role != "provenance" or not valid(ID, instance):
            denied()
        self.client = client
        self.instance = instance

    def read(self, object_id):
        if not valid(ID, object_id):
            denied()
        record = dict(shape(self.client.request({"instance": self.instance, "object_id": object_id}),
                            {"instance", "object_id", "sha256", "size_bytes", "status"}))
        if record.pop("instance") != self.instance or record.pop("status") != "verified":
            denied()
        try:
            obj, _, _ = fields(record)
            if obj != object_id:
                denied()
            return record
        except CustodyUnavailable:
            denied()
