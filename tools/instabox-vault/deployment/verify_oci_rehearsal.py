"""Verify standalone, secret-free OCI rehearsal outputs without extracting them."""

import argparse
import hashlib
import json
import re
import sys
import tarfile

DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
GIT_SHA = re.compile(r"[0-9a-f]{40}")
INDEX = "application/vnd.oci.image.index.v1+json"
MANIFEST = "application/vnd.oci.image.manifest.v1+json"
CONFIG = "application/vnd.oci.image.config.v1+json"
ATTESTATION = "application/vnd.in-toto+json"
INTOTO_TYPES = {"https://in-toto.io/Statement/v0.1", "https://in-toto.io/Statement/v1"}
PREDICATES = {"https://slsa.dev/provenance/v0.2", "https://slsa.dev/provenance/v1"}
PLATFORM = {"os": "linux", "architecture": "amd64"}
UNKNOWN = {"os": "unknown", "architecture": "unknown"}
SOURCE = "https://github.com/Jonathan-Harris1975/HIVE"
BASE_ENVS = {"PATH", "LANG", "GPG_KEY", "PYTHON_VERSION", "PYTHON_SHA256", "PYTHONUNBUFFERED",
             "PYTHON_PIP_VERSION", "PYTHON_GET_PIP_URL", "PYTHON_GET_PIP_SHA256", "PYTHON_SETUPTOOLS_VERSION"}
TARGETS = {"crypto-service-bootstrap", "transport"}
MAX_METADATA = 2 * 1024 * 1024
MAX_LAYER = 768 * 1024 * 1024


class InvalidLayout(Exception):
    pass


def ensure(condition):
    if not condition:
        raise InvalidLayout()


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def unique(pairs):
    result = {}
    for key, value in pairs:
        ensure(key not in result)
        result[key] = value
    return result


class Layout:
    def __init__(self, archive):
        self.archive = archive
        self.members = {}
        for member in archive.getmembers():
            name = member.name.removeprefix("./")
            if member.isdir():
                ensure(name.rstrip("/") in {"", "blobs", "blobs/sha256"})
                continue
            ensure(member.isfile() and not member.issparse() and name not in self.members)
            ensure(name in {"oci-layout", "index.json"} or re.fullmatch(r"blobs/sha256/[0-9a-f]{64}", name))
            self.members[name] = member
        ensure(len(self.members) <= 128)

    def reader(self, name, limit, exact=None):
        member = self.members[name]
        ensure(0 < member.size <= limit and (exact is None or exact == member.size))
        return self.archive.extractfile(member)

    def data(self, name):
        with self.reader(name, MAX_METADATA) as handle:
            return handle.read()

    def verify(self, descriptor, *, metadata=True):
        sha = descriptor["digest"]
        size = descriptor["size"]
        ensure(type(sha) is str and DIGEST.fullmatch(sha) and type(size) is int)
        with self.reader("blobs/sha256/" + sha[7:], MAX_METADATA if metadata else MAX_LAYER, size) as handle:
            if metadata:
                data = handle.read()
                ensure(digest(data) == sha)
                return json.loads(data, object_pairs_hook=unique)
            h = hashlib.file_digest(handle, "sha256")
            ensure("sha256:" + h.hexdigest() == sha)
            return None


def config_check(doc, target, revision):
    ensure(doc["os"] == "linux" and doc["architecture"] == "amd64")
    cfg = doc["config"]
    ensure(cfg["User"] == "10001:10001" and cfg["WorkingDir"] == "/opt/vault")
    labels = cfg["Labels"]
    ensure(labels["org.opencontainers.image.revision"] == revision
           and labels["org.opencontainers.image.source"] == SOURCE
           and labels["org.hive.private-vault.role"] == target)
    variables = cfg["Env"]
    ensure(type(variables) is list)
    keys = [line.split("=", 1)[0] for line in variables]
    ensure(len(keys) == len(set(keys)) and set(keys) <= BASE_ENVS and "PATH" in keys
           and all(type(line) is str and "=" in line for line in variables))
    cmd = cfg["Entrypoint"]
    if target == "crypto-service-bootstrap":
        ensure(cmd == ["python", "-I", "-B", "/opt/vault/crypto_bootstrap.py"])
    else:
        ensure(cmd[:5] == ["python", "-I", "-B", "-m", "uvicorn"] and cmd[-1] == "transport_service:app"
               and "--no-access-log" in cmd and "--no-proxy-headers" in cmd)


def inspect(archive, target, revision):
    ensure(target in TARGETS and type(revision) is str and GIT_SHA.fullmatch(revision))
    loc = Layout(archive)
    ensure(json.loads(loc.data("oci-layout"), object_pairs_hook=unique) == {"imageLayoutVersion": "1.0.0"})
    raw = loc.data("index.json")
    index = json.loads(raw, object_pairs_hook=unique)
    image_index_digest = digest(raw)
    ensure(index["schemaVersion"] == 2)
    entries = index["manifests"]
    # Some OCI exporters add a layout index pointing at the image index.
    if len(entries) == 1 and entries[0]["mediaType"] == INDEX:
        nested = loc.verify(entries[0])
        ensure(nested["schemaVersion"] == 2 and nested["mediaType"] == INDEX)
        image_index_digest = entries[0]["digest"]
        entries = nested["manifests"]
    ensure(len(entries) == 2 and all(entry["mediaType"] == MANIFEST for entry in entries))
    runnable, = [entry for entry in entries if entry["platform"] == PLATFORM]
    att, = [entry for entry in entries if entry["platform"] == UNKNOWN]
    ensure(runnable["digest"] != att["digest"]
           and att["annotations"]["vnd.docker.reference.digest"] == runnable["digest"]
           and att["annotations"]["vnd.docker.reference.type"] == "attestation-manifest")
    image = loc.verify(runnable)
    ensure(image["schemaVersion"] == 2 and image["mediaType"] == MANIFEST
           and image["config"]["mediaType"] == CONFIG and 0 < len(image["layers"]) <= 32)
    config_check(loc.verify(image["config"]), target, revision)
    for layer in image["layers"]:
        ensure(layer["mediaType"] in {"application/vnd.oci.image.layer.v1.tar+gzip",
                                      "application/vnd.oci.image.layer.v1.tar+zstd",
                                      "application/vnd.oci.image.layer.v1.tar"})
        loc.verify(layer, metadata=False)
    proof_image = loc.verify(att)
    ensure(proof_image["schemaVersion"] == 2 and proof_image["mediaType"] == MANIFEST)
    if "subject" in proof_image:
        ensure(proof_image["subject"]["digest"] == runnable["digest"])
    loc.verify(proof_image["config"])
    ensure(len(proof_image["layers"]) == 1)
    receipt, = proof_image["layers"]
    ensure(receipt["mediaType"] == ATTESTATION)
    statement = loc.verify(receipt)
    ensure(statement["_type"] in INTOTO_TYPES and statement["predicateType"] in PREDICATES
           and isinstance(statement["predicate"], dict)
           and statement["subject"] and all(s["digest"]["sha256"] == runnable["digest"][7:]
                                            for s in statement["subject"]))
    return {"archive_layout_index_digest": digest(raw), "image_index_digest": image_index_digest,
            "image_manifest_digest": runnable["digest"], "provenance_statement_digest": receipt["digest"],
            "revision": revision, "target": target, "provenance": "buildkit-unsigned-local"}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("archive")
    parser.add_argument("target", choices=sorted(TARGETS))
    parser.add_argument("revision")
    args = parser.parse_args()
    try:
        with tarfile.open(args.archive, "r:") as archive:
            result = inspect(archive, args.target, args.revision)
    except (InvalidLayout, tarfile.TarError, OSError, KeyError, TypeError, ValueError, AttributeError, OverflowError):
        print("Private OCI rehearsal rejected an invalid image or attestation", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
