"""Fixed typed SAGE R2 transport; never forwards provider credentials or URLs."""
from __future__ import annotations

import base64
import json
import re
from datetime import datetime
from typing import Any

import httpx
from app.storage.r2 import ClientError

ORIGIN = "https://sage.jonathan-harris.online/v1/egress/hive/r2/"
TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}")
MAX_PUT = 100 * 1024 * 1024
MAX_DOWNLOAD = 512 * 1024 * 1024


def configured(settings, read: bool) -> bool:
    token = (settings.hive_r2_egress_read_token if read else settings.hive_r2_egress_write_token).get_secret_value()
    other = (settings.hive_r2_egress_write_token if read else settings.hive_r2_egress_read_token).get_secret_value()
    return bool(TOKEN.fullmatch(token) and token != other
                and not any((settings.cf_r2_access_key_id, settings.cf_r2_secret_access_key,
                             settings.r2_read_access_key_id, settings.r2_read_secret_access_key))
                and token not in {settings.admin_bearer_token, settings.github_token,
                                  settings.d1_api_key, settings.openrouter_api_key,
                                  settings.aims_api_key, settings.rams_api_key})


def fail(op: str, status: int = 503) -> ClientError:
    code = {404: "NoSuchKey", 412: "PreconditionFailed", 403: "AccessDenied"}.get(status, "SageUnavailable")
    return ClientError({"Error": {"Code": code, "Message": "SAGE R2 operation not confirmed"},
                        "ResponseMetadata": {"HTTPStatusCode": status}}, op)


class Body:
    def __init__(self, response, client, size):
        self.response, self.client = response, client
        self.iterator = response.iter_raw()
        self.pending = b""
        self.size = size
        self.received = 0

    def read(self, size=-1):
        out = bytearray(self.pending)
        self.pending = b""
        try:
            while size < 0 or len(out) < size:
                chunk = next(self.iterator)
                self.received += len(chunk)
                if self.received > self.size:
                    raise OSError("SAGE R2 size mismatch")
                out.extend(chunk)
        except StopIteration:
            self.close()
            if self.received != self.size:
                raise OSError("SAGE R2 size mismatch")
        except Exception:
            self.close()
            raise OSError("SAGE stream interrupted") from None
        if size >= 0:
            self.pending = bytes(out[size:])
            del out[size:]
        return bytes(out)

    def close(self):
        self.response.close()
        self.client.close()


class SageR2Client:
    def __init__(self, settings, read_only: bool):
        self.settings = settings
        self.read_only = read_only

    def _lane(self, bucket: str, write: bool):
        matches = [x for x in self.settings.r2_all_lanes if x["bucket"] == bucket]
        if len(matches) != 1 or not matches[0]["readable"] or (write and not matches[0]["writable"]):
            raise fail("scope", 403)
        return matches[0]["lane"]

    def _call(self, op, bucket, args, body=None, body_size=None):
        write = op in {"put", "delete"}
        if write and self.read_only or not configured(self.settings, self.read_only):
            raise fail(op, 403)
        lane = self._lane(bucket, write)
        token = (self.settings.hive_r2_egress_read_token if self.read_only else self.settings.hive_r2_egress_write_token).get_secret_value()
        params = {"lane": lane, "bucket": bucket, **args}
        headers = {"Authorization": "Bearer " + token, "Cache-Control": "no-store"}
        client = httpx.Client(follow_redirects=False, trust_env=False, timeout=self.settings.r2_read_timeout_seconds)
        response = None
        try:
            if body is None:
                request = client.build_request("POST", ORIGIN + op, json=params, headers=headers)
            else:
                headers["X-Sage-R2-Parameters"] = base64.urlsafe_b64encode(json.dumps(params, separators=(",", ":")).encode()).decode()
                headers["Content-Length"] = str(body_size if body_size is not None else len(body))
                request = client.build_request("POST", ORIGIN + op, content=body, headers=headers)
            response = client.send(request, stream=True)
            if response.status_code != 200:
                # Only the exact typed worker result may establish absence or
                # atomic conditional-write conflict; gateway errors stay unknown.
                data = bytearray()
                for chunk in response.iter_bytes():
                    data.extend(chunk)
                    if len(data) > 4096:
                        raise fail(op)
                error = json.loads(data)
                code = {404: "not_found", 412: "precondition_failed", 403: "outside_scope"}.get(response.status_code)
                raise fail(op, response.status_code if code and error.get("code") == code else 503)
            if op == "get":
                if response.headers.get("X-Sage-R2-Result") != "hive-r2-v1":
                    raise fail(op)
                meta = json.loads(base64.b64decode(response.headers["X-Sage-R2-Metadata"]))
                if not isinstance(meta, dict) or type(meta.get("ContentLength")) is not int or not 0 <= meta["ContentLength"] <= MAX_DOWNLOAD:
                    raise fail(op)
                meta["Body"] = Body(response, client, meta["ContentLength"])
                return dates(meta)
            data = bytearray()
            for chunk in response.iter_bytes():
                data.extend(chunk)
                if len(data) > 4 * 1024 * 1024:
                    raise fail(op)
            value = json.loads(data)
            if value.get("contract") != "hive-r2-v1" or value.get("operation") != op or not isinstance(value.get("result"), dict):
                raise fail(op)
            result = value["result"]
            for entry in result.get("Contents", []):
                dates(entry)
            return dates(result)
        except ClientError:
            raise
        except Exception:
            raise fail(op) from None
        finally:
            if op != "get" or response is None or "meta" not in locals() or "Body" not in meta:
                if response is not None:
                    response.close()
                client.close()

    def list_objects_v2(self, *, Bucket, **args):
        return self._call("list", Bucket, args)

    def head_object(self, *, Bucket, Key):
        return self._call("head", Bucket, {"Key": Key})

    def get_object(self, *, Bucket, Key):
        return self._call("get", Bucket, {"Key": Key})

    def put_object(self, *, Bucket, Key, Body, **args):
        if not isinstance(Body, bytes) or len(Body) > MAX_PUT:
            raise ValueError("SAGE R2 put exceeds supported single-object limit")
        return self._call("put", Bucket, {"Key": Key, **args}, Body)

    def upload_stream(self, handle, size: int, Bucket, Key, ExtraArgs):
        # The existing R2Storage ingestion boundary owns the file descriptor.
        # Never accept or resolve a caller-provided filesystem path here.
        if type(size) is not int or not 0 <= size <= MAX_PUT:
            raise ValueError("SAGE R2 upload exceeds supported single-object limit")
        return self._call("put", Bucket, {"Key": Key, **ExtraArgs},
                          iter(lambda: handle.read(1024 * 1024), b""), size)

    def delete_objects(self, *, Bucket, Delete):
        return self._call("delete", Bucket, {"Delete": Delete})


def dates(value: dict[str, Any]):
    if "LastModified" in value:
        value["LastModified"] = datetime.fromisoformat(value["LastModified"].replace("Z", "+00:00"))
    return value
