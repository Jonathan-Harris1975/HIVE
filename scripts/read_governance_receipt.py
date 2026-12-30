"""Inspect the existing monthly governance job without waking HIVE.

No production admin bearer, provider credentials, HIVE endpoint, follow-redirect,
or POST. The SAGE receipt is a narrow projection of HIVE's durable D1 record.
"""
import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

ORIGIN = "https://sage.jonathan-harris.online"
AUDIENCE = ORIGIN + "/hive-monthly-governance-read"
RECEIPT_PREFIX = ORIGIN + "/v1/receipts/hive/monthly-governance/"
PERIOD = re.compile(r"20[0-9]{2}-(0[1-9]|1[0-2])")
TOKEN = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


class ReceiptError(RuntimeError):
    """Fixed failure vocabulary; never include token or raw response."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def read_json(endpoint, bearer, *, opener=None, maximum=16384):
    if opener is None:
        opener = urllib.request.build_opener(NoRedirect())
    request = urllib.request.Request(endpoint, method="GET", headers={
        "Authorization": "Bearer " + bearer, "Accept": "application/json",
        "Cache-Control": "no-store",
    })
    try:
        with opener.open(request, timeout=20) as response:
            if response.status != 200 or not response.headers.get("Content-Type", "").lower().startswith("application/json"):
                raise ReceiptError("Unexpected response")
            raw = response.read(maximum + 1)
            if len(raw) > maximum:
                raise ReceiptError("Response exceeds limit")
            result = json.loads(raw)
    except urllib.error.HTTPError as error:
        # Only a valid SAGE no-record envelope distinguishes absence from
        # a disabled route. Never print error bodies or follow a redirect.
        if endpoint.startswith(RECEIPT_PREFIX) and error.code == 404:
            try:
                if error.headers.get("Content-Type", "").lower().startswith("application/json"):
                    raw = error.read(maximum + 1)
                    if len(raw) <= maximum:
                        body = json.loads(raw)
                        return error.code, body if isinstance(body, dict) else None
            except (OSError, ValueError):
                pass
        return error.code, None
    except (TimeoutError, urllib.error.URLError, ValueError):
        raise ReceiptError("Connection or response error") from None
    if not isinstance(result, dict):
        raise ReceiptError("Response shape not verified")
    return 200, result


def reporting_period(raw, now=None):
    now = now or datetime.now(timezone.utc)
    period = raw.strip()
    if not period:
        period = (now.date().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    if not PERIOD.fullmatch(period) or period >= now.strftime("%Y-%m"):
        raise ReceiptError("Reporting period must be a previously completed UTC month")
    return period


def issuer_endpoint(raw):
    value = urllib.parse.urlsplit(raw)
    if (
        value.scheme != "https" or value.username or value.password or value.port not in (None, 443)
        or value.fragment or not value.hostname
        or not (value.hostname == "actions.githubusercontent.com" or value.hostname.endswith(".actions.githubusercontent.com"))
    ):
        raise ReceiptError("GitHub workload token endpoint not verified")
    params = urllib.parse.parse_qsl(value.query, keep_blank_values=True)
    if any(key == "audience" for key, _ in params):
        raise ReceiptError("Unexpected audience in token endpoint")
    params.append(("audience", AUDIENCE))
    return urllib.parse.urlunsplit(value._replace(query=urllib.parse.urlencode(params)))


def get_receipt(period, environment=None, opener=None):
    env = os.environ if environment is None else environment
    endpoint = issuer_endpoint(env.get("ACTIONS_ID_TOKEN_REQUEST_URL", ""))
    bootstrap = env.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "")
    if not bootstrap:
        raise ReceiptError("GitHub OIDC identity not available")
    code, token_response = read_json(endpoint, bootstrap, opener=opener)
    jwt = (token_response or {}).get("value")
    if code != 200 or not isinstance(jwt, str) or len(jwt) > 8192 or not TOKEN.fullmatch(jwt):
        raise ReceiptError("GitHub OIDC identity not verified")
    code, body = read_json(RECEIPT_PREFIX + period, jwt, opener=opener, maximum=2048)
    if code == 404:
        if body == {"ok": True, "found": False, "period": period}:
            return None
        raise ReceiptError("No verified job receipt (not found or route disabled)")
    if code != 200 or not isinstance(body, dict) or set(body) != {"ok", "found", "period", "state"}:
        raise ReceiptError(f"Private receipt read failed: HTTP {code}")
    if body["ok"] is not True or body["found"] is not True or body["period"] != period:
        raise ReceiptError("Job identity not verified")
    state = body["state"]
    if not isinstance(state, dict) or set(state) != {"status", "claimed_at", "finished_at"}:
        raise ReceiptError("Job state shape not verified")
    if state["status"] not in {"completed", "failed", "claimed"}:
        raise ReceiptError("Unknown job status")
    if not isinstance(state["claimed_at"], str) or state["status"] == "claimed" and state["finished_at"] is not None:
        raise ReceiptError("Job timestamps not verified")
    if state["status"] in {"completed", "failed"} and not isinstance(state["finished_at"], str):
        raise ReceiptError("Terminal job timestamps not verified")
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("inspect", "preflight", "verify"), required=True)
    args = parser.parse_args()
    if args.mode == "verify" and os.environ.get("EXECUTE") == "true":
        raise ReceiptError("Execution is owned by the existing guarded MAST governance scheduler. No job started.")
    period = reporting_period(os.environ.get("PERIOD", ""))
    state = get_receipt(period)
    print("Reporting period:", period)
    if state is None:
        print("No exact D1 job claim found; absence does not exclude legacy execution or report writes.")
        if args.mode == "preflight":
            return
        raise ReceiptError("Job status not available; no execution attempted")
    print("Job found: True")
    print("Job status:", state["status"])
    print("Claimed at:", state["claimed_at"])
    print("Finished at:", state["finished_at"])
    print("Read-only receipt from canonical D1; HIVE not woken. No governance execution or report verification.")
    if args.mode == "preflight":
        print("Runtime readiness and configuration are verified independently through MAST private checks.")
    if state["status"] != "completed":
        raise ReceiptError("Governance remains claimed or failed; investigate, do not replay")


if __name__ == "__main__":
    try:
        main()
    except ReceiptError as error:
        sys.exit(str(error))
