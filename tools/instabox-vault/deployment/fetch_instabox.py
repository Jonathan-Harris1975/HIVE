"""Build-only extraction of one digest-pinned Linux amd64 provider binary."""

import base64
import hashlib
import hmac
import io
from pathlib import Path
import re
import tarfile
import urllib.request

URL = "https://registry.npmjs.org/instabox/-/instabox-0.8.837.tgz"
TARBALL_SHA512 = base64.b64decode(
    "v0ovi46HDDLvktDqXZyGBnaag54JkLaLIChUPEpKYokXzsAHYynfWy9Qdb26QURUE2MwcmUjRnW1Nj+2TbteFA=="
)
BINARY = "package/cli/instabox-linux-amd64"
HASHES = "package/cli/SHA256SUMS"
TARGET = Path("/opt/instabox/0.8.837/instabox")
MAX_ARCHIVE = 200 * 1024 * 1024
MAX_BIN = 80 * 1024 * 1024


def extract_exact(archive, name, limit):
    items = [m for m in archive.getmembers() if m.name == name]
    if len(items) != 1 or not items[0].isfile() or not 0 < items[0].size <= limit:
        raise ValueError("Unexpected official package layout")
    with archive.extractfile(items[0]) as f:
        return f.read(limit + 1)


def main():
    with urllib.request.urlopen(URL, timeout=45) as response:
        if response.geturl() != URL:
            raise ValueError("Unexpected official package redirect")
        package = response.read(MAX_ARCHIVE + 1)
    if len(package) > MAX_ARCHIVE or not hmac.compare_digest(hashlib.sha512(package).digest(), TARBALL_SHA512):
        raise ValueError("Official package digest mismatch")
    with tarfile.open(fileobj=io.BytesIO(package), mode="r:gz") as archive:
        binary = extract_exact(archive, BINARY, MAX_BIN)
        checksums = extract_exact(archive, HASHES, 8192).decode("ascii")
    matches = [row.split()[0] for row in checksums.splitlines()
               if re.fullmatch(r"[a-f0-9]{64}\s+\*?(?:\./)?instabox-linux-amd64", row)]
    if len(matches) != 1 or not hmac.compare_digest(hashlib.sha256(binary).hexdigest(), matches[0]):
        raise ValueError("Official binary digest mismatch")
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    with TARGET.open("xb") as out:
        out.write(binary)
    TARGET.chmod(0o555)


if __name__ == "__main__":
    main()
