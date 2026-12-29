import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import instabox_transport as ib


class TestCustody(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.incoming = self.root / "sealed"
        self.incoming.mkdir(mode=0o700)
        self.remote = self.root / "remote"
        self.restored = self.root / "restore"
        self.restored.mkdir(mode=0o700)
        self.obj = "0776" * 8
        self.filename = self.obj + ".gpg"
        self.blob = b"\x85opaque-ciphertext-fixture"
        self.source = self.incoming / self.filename
        self.source.write_bytes(self.blob)
        self.source.chmod(0o600)
        self.meta = dict(object_id=self.obj, sha256=hashlib.sha256(self.blob).hexdigest(),
                         size_bytes=len(self.blob))
        self.machine = "m_abcdefghijklmnop"
        self.calls = []
        self.machine_state = {"id": self.machine, "free": True, "state": "running", "desiredState": "running"}
        self.wake_permitted = True

    def invoke(self, args, payload=None):
        self.calls.append(args)
        if args[0] == "get":
            self.assertEqual(args, ["get", self.machine, "--json"])
            self.assertIsNone(payload)
            return json.dumps(self.machine_state).encode()
        if args[0] == "wake":
            self.assertEqual(args, ["wake", self.machine])
            self.assertIsNone(payload)
            if self.wake_permitted:
                self.machine_state.update(state="running", desiredState="running")
            return b""
        if args[0] == "cp":
            self.assertEqual(args[1], f"{self.machine}:{ib.REMOTE}/{self.filename}")
            path = Path(args[2])
            path.write_bytes((self.remote / self.filename).read_bytes())
            path.chmod(0o600)
            return b""
        self.assertEqual(args[:7], ["exec", self.machine, "--timeout", "60", "--stdin", "--", "python3"])
        self.assertEqual(args[7:10], ["-I", "-B", "-c"])
        self.assertEqual(args[11], ib.REMOTE)
        return subprocess.check_output([sys.executable, "-I", "-B", "-c", args[10],
                                        str(self.remote), *args[12:]], input=payload,
                                       stderr=subprocess.DEVNULL)

    def action(self, direction="store", root=None, meta=None):
        return ib.run(direction, root or self.incoming, self.machine,
                      json.dumps(self.meta if meta is None else meta).encode(), self.invoke)

    def test_store_idempotent_and_restore_exact_bytes(self):
        self.assertEqual(self.action()["status"], "stored")
        self.assertEqual(self.action()["status"], "stored")
        self.assertEqual(self.action("restore-internal", self.restored)["status"], "restored_internal")
        self.assertEqual((self.restored / self.filename).read_bytes(), self.blob)

    def test_running_machine_needs_no_wake(self):
        self.action()
        self.assertEqual([x[0] for x in self.calls], ["get", "exec"])

    def test_idle_pause_is_woken_once_before_mutation_and_verified(self):
        self.machine_state.update(state="paused", desiredState="paused")
        self.action()
        self.assertEqual([x[0] for x in self.calls], ["get", "wake", "get", "exec"])

    def test_idle_pause_is_woken_once_before_restore(self):
        self.action()
        self.calls.clear()
        self.machine_state.update(state="paused", desiredState="paused")
        self.assertEqual(self.action("restore-internal", self.restored)["status"], "restored_internal")
        self.assertEqual([x[0] for x in self.calls], ["get", "wake", "get", "cp"])

    def test_manual_pause_stays_paused_even_if_wake_returns_success(self):
        self.machine_state.update(state="paused", desiredState="paused")
        self.wake_permitted = False
        with self.assertRaises(ValueError):
            self.action()
        self.assertEqual([x[0] for x in self.calls], ["get", "wake", "get"])
        self.assertFalse(self.remote.exists())

    def test_current_provider_suspended_state_wakes_once_before_storage_and_restore(self):
        # Exact documented-by-live-GET fields on a naturally idle-paused free machine.
        self.machine_state.update(state="suspended", desiredState="suspended")
        self.assertEqual(self.action()["status"], "stored")
        self.assertEqual([x[0] for x in self.calls], ["get", "wake", "get", "exec"])
        self.calls.clear()
        self.machine_state.update(state="suspended", desiredState="suspended")
        self.assertEqual(self.action("restore-internal", self.restored)["status"], "restored_internal")
        self.assertEqual([x[0] for x in self.calls], ["get", "wake", "get", "cp"])
        self.assertEqual((self.restored / self.filename).read_bytes(), self.blob)

    def test_manual_suspension_or_ambiguous_desired_state_never_forces_resume(self):
        self.machine_state.update(state="suspended", desiredState="suspended")
        self.wake_permitted = False
        with self.assertRaises(ValueError):
            self.action()
        self.assertEqual([x[0] for x in self.calls], ["get", "wake", "get"])
        self.assertFalse(self.remote.exists())
        for desired in ("running", "stopped", "paused", None):
            with self.subTest(desired=desired):
                self.calls.clear()
                self.machine_state.update(state="suspended", desiredState=desired)
                with self.assertRaises(ValueError):
                    self.action()
                self.assertEqual([x[0] for x in self.calls], ["get"])
                self.assertFalse(self.remote.exists())

    def test_paid_wrong_identity_and_transitional_or_stopped_machine_are_denied(self):
        for change in ({"free": False}, {"id": "m_wrongwrongwrongwrong"},
                       {"state": "starting"}, {"state": "stopped"},
                       {"desiredState": "paused"}):
            with self.subTest(change=change):
                self.calls.clear()
                self.machine_state = {"id": self.machine, "free": True,
                                      "state": "running", "desiredState": "running", **change}
                with self.assertRaises(ValueError):
                    self.action()
                self.assertEqual([x[0] for x in self.calls], ["get"])

    def test_failed_or_timed_out_wake_never_attempts_custody(self):
        for exc in (subprocess.CalledProcessError(5, ["wake"]),
                    subprocess.TimeoutExpired(["wake"], 50)):
            self.calls.clear()
            self.machine_state.update(state="paused", desiredState="paused")
            def failed(args, payload=None):
                if args[0] == "wake":
                    self.calls.append(args)
                    raise exc
                return self.invoke(args, payload)
            with self.assertRaises(subprocess.SubprocessError):
                ib.run("store", self.incoming, self.machine, json.dumps(self.meta).encode(), failed)
            self.assertEqual([x[0] for x in self.calls], ["get", "wake"])
            self.assertFalse(self.remote.exists())

    def test_malformed_or_duplicate_state_is_denied(self):
        for raw in (b"not-json", b'{"id":"x","id":"y"}', b"x" * 4097):
            calls = []
            def malformed(args, payload=None):
                calls.append(args)
                return raw
            with self.assertRaises(ValueError):
                ib.run("store", self.incoming, self.machine, json.dumps(self.meta).encode(), malformed)
            self.assertEqual([x[0] for x in calls], ["get"])

    def test_digest_failure_never_invokes_provider(self):
        with self.assertRaises(ValueError):
            self.action(meta={**self.meta, "sha256": "e" * 64})
        self.assertEqual(self.calls, [])

    def test_file_symlink_never_invokes_provider(self):
        raw = self.root / "same-bytes"
        self.source.rename(raw)
        self.source.symlink_to(raw)
        with self.assertRaises(OSError):
            self.action()
        self.assertEqual(self.calls, [])

    def test_plain_bytes_denied_even_with_correct_hash(self):
        data = b"plaintext"
        self.source.write_bytes(data)
        with self.assertRaises(ValueError):
            self.action(meta={**self.meta, "size_bytes": len(data),
                              "sha256": hashlib.sha256(data).hexdigest()})
        self.assertEqual(self.calls, [])

    def test_conflict_does_not_overwrite_remote_file(self):
        self.action()
        other = b"untouched existing object"
        dest = self.remote / self.filename
        dest.write_bytes(other)
        with self.assertRaises(subprocess.CalledProcessError):
            self.action()
        self.assertEqual(dest.read_bytes(), other)

    def test_corruption_fails_restore_without_publishing_local_file(self):
        self.action()
        (self.remote / self.filename).write_bytes(self.blob[:-1] + b"X")
        with self.assertRaises(ValueError):
            self.action("restore-internal", self.restored)
        self.assertEqual(list(self.restored.iterdir()), [])

    def test_restore_never_overwrites_existing_file(self):
        self.action()
        dest = self.restored / self.filename
        dest.write_bytes(b"already present")
        dest.chmod(0o600)
        with self.assertRaises(ValueError):
            self.action("restore-internal", self.restored)
        self.assertEqual(dest.read_bytes(), b"already present")

    def test_reject_malformed_or_duplicate_descriptor(self):
        for payload in ('{"object_id":"../x"}', '{"object_id":1,"object_id":2}'):
            with self.assertRaises(ValueError):
                ib.receipt(payload)


if __name__ == "__main__":
    unittest.main()
