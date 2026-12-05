import unittest
from routine_action_admission import action_pin_updates, harden_runner_release_resolver


class HardenRunnerAdmissionTests(unittest.TestCase):
    old = "a" * 40
    new = "b" * 40
    prefix = "/repos/step-security/harden-runner"

    def setUp(self):
        self.tags = {"v2.21.1": self.old, "v2.24.0": self.new}
        self.immutable = True
        self.verified = True
        self.moved = False

    def get(self, path):
        path = path.removeprefix(self.prefix)
        if path == "/tags?per_page=100&page=1":
            return [{"name": tag, "commit": {"sha": sha}} for tag, sha in self.tags.items()]
        if path.startswith("/releases/tags/"):
            return {"tag_name": path.rsplit("/", 1)[1], "immutable": self.immutable,
                    "draft": False, "prerelease": False, "published_at": "2026-12-04T12:00:00Z"}
        if path.startswith("/git/commits/"):
            return {"sha": path.rsplit("/", 1)[1], "verification": {"verified": self.verified, "reason": "valid"}}
        if path.startswith("/git/ref/tags/"):
            return {"object": {"type": "commit", "sha": self.old if self.moved else self.tags[path.rsplit("/", 1)[1]]}}
        raise AssertionError(path)

    def line(self, sha, comment="v2"):
        return f"      - uses: step-security/harden-runner@{sha} # {comment}\n"

    def changes(self, old=None, new=None):
        resolver = harden_runner_release_resolver(self.get)
        return action_pin_updates(old or self.line(self.old), new or self.line(self.new), resolver)

    def test_accepts_only_exact_pins_for_signed_immutable_forward_releases(self):
        self.assertEqual(self.changes(), {("step-security/harden-runner", "v2.24.0", self.new)})
        self.assertIsNone(self.changes(self.line(self.new), self.line(self.old)))
        self.assertIsNone(self.changes(new=self.line(self.new, "v3")))
        self.assertIsNone(self.changes(self.line(self.old) + "contents: read\n", self.line(self.new) + "contents: write\n"))

    def test_rejects_mutable_unsigned_ambiguous_missing_and_moved_refs(self):
        for field in ("immutable", "verified"):
            setattr(self, field, False)
            self.assertIsNone(self.changes())
            setattr(self, field, True)
        self.moved = True
        self.assertIsNone(self.changes())
        self.moved = False
        self.tags["v2.24.1"] = self.new
        self.assertIsNone(self.changes())
        self.tags.pop("v2.24.1")
        self.tags.pop("v2.24.0")
        self.assertIsNone(self.changes())

    def test_unbounded_tag_scan_is_not_proof(self):
        resolve = harden_runner_release_resolver(lambda _: [{"name": "v2.24.0", "commit": {"sha": self.new}}] * 100)
        with self.assertRaisesRegex(ValueError, "proof budget"):
            resolve(self.new)
