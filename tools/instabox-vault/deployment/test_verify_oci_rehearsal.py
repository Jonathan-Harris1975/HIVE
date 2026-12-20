"""OCI verifier fixtures: no registry, Docker, providers, or user material."""

import io
import json
import tarfile
import unittest

from verify_oci_rehearsal import (
    ATTESTATION, CONFIG, INDEX, MANIFEST, SOURCE, InvalidLayout, digest, inspect,
)

REVISION = "a" * 40
TARGET = "crypto-service-bootstrap"


def archive_fixture(*, nested=False, wrong_subject=False, wrong_role=False,
                    unauthorized_env=False, corrupt_layer=False, foreign_entry=False):
    files = {}

    def json_bytes(data):
        return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()

    def put(payload, media_type):
        raw = payload if isinstance(payload, bytes) else json_bytes(payload)
        ident = digest(raw)
        files["blobs/sha256/" + ident[7:]] = raw
        return {"digest": ident, "mediaType": media_type, "size": len(raw)}

    config = put({"architecture": "amd64", "os": "linux", "config": {
        "User": "10001:10001", "WorkingDir": "/opt/vault",
        "Env": ["PATH=/usr/bin"] + (["UNAPPROVED_VALUE=synthetic"] if unauthorized_env else []),
        "Entrypoint": ["python", "-I", "-B", "/opt/vault/crypto_bootstrap.py"],
        "Labels": {"org.opencontainers.image.revision": REVISION, "org.opencontainers.image.source": SOURCE,
                   "org.hive.private-vault.role": "transport" if wrong_role else TARGET},
    }}, CONFIG)
    layer = put(b"synthetic-linux-layer", "application/vnd.oci.image.layer.v1.tar+gzip")
    if corrupt_layer:
        files["blobs/sha256/" + layer["digest"][7:]] = b"corrupted"
    image = put({"schemaVersion": 2, "mediaType": MANIFEST, "config": config, "layers": [layer]}, MANIFEST)
    image["platform"] = {"architecture": "amd64", "os": "linux"}
    proof = put({"_type": "https://in-toto.io/Statement/v0.1",
                 "predicateType": "https://slsa.dev/provenance/v0.2", "predicate": {},
                 "subject": [{"name": "synthetic-image", "digest": {
                     "sha256": "e" * 64 if wrong_subject else image["digest"][7:]}}]}, ATTESTATION)
    attestation_image = put({"schemaVersion": 2, "mediaType": MANIFEST, "config": put({}, CONFIG),
                             "layers": [proof]}, MANIFEST)
    attestation_image["platform"] = {"architecture": "unknown", "os": "unknown"}
    attestation_image["annotations"] = {"vnd.docker.reference.digest": image["digest"],
                                         "vnd.docker.reference.type": "attestation-manifest"}
    inner = {"schemaVersion": 2, "mediaType": INDEX, "manifests": [image, attestation_image]}
    index = {"schemaVersion": 2, "manifests": [put(inner, INDEX)]} if nested else inner
    files["index.json"] = json_bytes(index)
    files["oci-layout"] = b'{"imageLayoutVersion":"1.0.0"}'
    if foreign_entry:
        files["../unapproved"] = b"ordinary synthetic text"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        for path, data in files.items():
            info = tarfile.TarInfo(path)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    buf.seek(0)
    return buf, image["digest"], proof["digest"]


class RehearsalTest(unittest.TestCase):
    def test_validates_flat_and_nested_exact_manifest_and_unsigned_subject(self):
        for nested in (True, False):
            buf, image, proof = archive_fixture(nested=nested)
            with self.subTest(nested=nested), tarfile.open(fileobj=buf) as t:
                result = inspect(t, TARGET, REVISION)
                self.assertEqual(result["image_manifest_digest"], image)
                self.assertEqual(result["provenance_statement_digest"], proof)
                self.assertEqual(result["provenance"], "buildkit-unsigned-local")
                self.assertEqual(result["revision"], REVISION)
                self.assertEqual(result["archive_layout_index_digest"] != result["image_index_digest"], nested)

    def test_modified_layers_wrong_attestation_role_and_unknown_environment_fail_closed(self):
        for case in ("wrong_subject", "wrong_role", "unauthorized_env", "corrupt_layer", "foreign_entry"):
            buf, _, _ = archive_fixture(**{case: True})
            with self.subTest(case=case), tarfile.open(fileobj=buf) as t, self.assertRaises(InvalidLayout):
                inspect(t, TARGET, REVISION)

    def test_wrong_source_revision_is_not_accepted(self):
        buf, _, _ = archive_fixture()
        with tarfile.open(fileobj=buf) as t, self.assertRaises(InvalidLayout):
            inspect(t, TARGET, "b" * 40)


if __name__ == "__main__":
    unittest.main(verbosity=2)
