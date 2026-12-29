"""Authenticated, metadata-only ingestion claim client. Never authorises exports."""

from http.client import HTTPSConnection, HTTPException
import hmac
import json
import re

ID = re.compile(r"[0-9a-f]{32}")
TOKEN = re.compile(r"[A-Za-z0-9_-]{43,86}")
HOST = re.compile(r"hive-vault-ingestion-claims\.[a-z0-9][a-z0-9-]{0,62}\.[a-z]{2,24}")
ACCESS_ID = re.compile(r"[0-9a-f]{32}\.access")
# Cloudflare Access issues both legacy 64-character hex credentials and
# current 54-character URL-safe opaque credentials. No whitespace or
# header delimiters are permitted; the provider still authenticates them.
ACCESS_SECRET = re.compile(r"(?:[0-9a-f]{64}|[A-Za-z0-9_-]{54})")
PATH = "/v1/ingestion-claims"
TTL = 90
MAX_CIPHERTEXT = 9 * 1024 * 1024
SHA256 = re.compile(r"[0-9a-f]{64}")


class ClaimUnavailable(RuntimeError):
    pass


def json_bytes(doc):
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


class IngestionClaims:
    def __init__(self, *, host, token, access_id, access_secret, connect=HTTPSConnection):
        if not all((HOST.fullmatch(host), TOKEN.fullmatch(token), ACCESS_ID.fullmatch(access_id),
                    ACCESS_SECRET.fullmatch(access_secret))):
            raise ClaimUnavailable("Unavailable")
        self.host = host
        self.token = token
        self.access_id = access_id
        self.access_secret = access_secret
        self.connect = connect

    def claim(self, instance, job_id, issued_at, digest, size):
        if not (ID.fullmatch(instance) and ID.fullmatch(job_id)
                and type(issued_at) is int and 0 < issued_at < 10**11
                and SHA256.fullmatch(digest) and type(size) is int and 0 < size <= MAX_CIPHERTEXT):
            raise ClaimUnavailable("Unavailable")
        expires_at = issued_at + TTL
        request = json_bytes({"instance": instance, "job_id": job_id,
                              "issued_at": issued_at, "expires_at": expires_at,
                              "sha256": digest, "size_bytes": size})
        conn = self.connect(self.host, 443, timeout=8)
        try:
            conn.request("POST", PATH, request, {"Authorization": "Bearer " + self.token,
                          "CF-Access-Client-Id": self.access_id, "CF-Access-Client-Secret": self.access_secret,
                          "Content-Type": "application/json", "Content-Length": str(len(request)),
                          "Accept": "application/json"})
            response = conn.getresponse()
            length = response.headers.get_all("Content-Length", [])
            if (response.status != 201 or response.headers.get_all("Content-Type", []) != ["application/json"]
                    or response.getheader("Transfer-Encoding") or response.getheader("Content-Encoding")
                    or len(length) != 1 or not re.fullmatch(r"[1-9][0-9]{0,2}", length[0])
                    or int(length[0]) > 512):
                raise ClaimUnavailable("Unavailable")
            raw = response.read(int(length[0]) + 1)
            if len(raw) != int(length[0]):
                raise ClaimUnavailable("Unavailable")
            receipt = json.loads(raw)
            if (type(receipt) is not dict or set(receipt) != {"instance", "job_id", "claimed_at", "sha256", "size_bytes"}
                    or json_bytes(receipt) != raw or type(receipt["instance"]) is not str
                    or type(receipt["job_id"]) is not str or type(receipt["claimed_at"]) is not int
                    or type(receipt["sha256"]) is not str or type(receipt["size_bytes"]) is not int
                    or not hmac.compare_digest(receipt["sha256"], digest) or receipt["size_bytes"] != size
                    or not hmac.compare_digest(receipt["instance"], instance)
                    or not hmac.compare_digest(receipt["job_id"], job_id)
                    or not issued_at <= receipt["claimed_at"] < expires_at):
                raise ClaimUnavailable("Unavailable")
            return True
        except (OSError, HTTPException, ValueError, TypeError, RecursionError):
            raise ClaimUnavailable("Unavailable") from None
        finally:
            conn.close()
