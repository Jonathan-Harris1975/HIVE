"""Build-only verified download of the official linux/amd64 release asset."""
import hashlib
import os
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

VERSION = "2026.12.2"
EXPECTED = "758796d8fdea3c095a6899865e50a7a80b99d12d63a6e0e881ac14dcb1da51c2"
ORIGIN = "https://github.com/cloudflare/cloudflared/releases/download"
ALLOWED = {"github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}
LIMIT = 80 * 1024 * 1024


class ReleaseRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlsplit(newurl)
        if parsed.scheme != "https" or parsed.hostname not in ALLOWED or parsed.username or parsed.password or parsed.port:
            raise RuntimeError("unexpected Cloudflare vendor asset origin")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def main():
    directory = Path("/opt/vault-tunnel")
    directory.mkdir(mode=0o755, parents=True, exist_ok=False)
    pending = directory / "unverified"
    binary = directory / "cloudflared"
    request = Request(f"{ORIGIN}/{VERSION}/cloudflared-linux-amd64", headers={"Accept-Encoding": "identity"})
    try:
        computed = hashlib.sha256()
        total = 0
        expires = monotonic() + 180
        with build_opener(ReleaseRedirect()).open(request, timeout=25) as response, pending.open("xb") as out:
            while part := response.read(256 * 1024):
                total += len(part)
                if total > LIMIT or monotonic() > expires:
                    raise RuntimeError("Cloudflare vendor asset exceeds limits")
                computed.update(part)
                out.write(part)
        if not total or computed.hexdigest() != EXPECTED:
            raise RuntimeError("Cloudflare vendor asset checksum mismatch")
        pending.chmod(0o755)
        os.replace(pending, binary)
    finally:
        pending.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
