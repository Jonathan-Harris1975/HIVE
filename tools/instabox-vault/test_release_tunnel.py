"""Unit fixtures and a native Linux unprivileged Docker boundary test."""
import fcntl
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import unittest

import release_tunnel_supervisor as S

DUMMY = "D" * 60
LEAF = """
import os, sys
uid=int(sys.argv[1]); assert os.getresuid()==(uid,)*3 and os.getresgid()==(uid,)*3 and not os.getgroups()
rows=dict(x.split(':',1) for x in open('/proc/self/status') if ':' in x)
assert rows['NoNewPrivs'].strip()=='1' and all(int(rows[k],16)==0 for k in ('CapInh','CapPrm','CapEff','CapBnd','CapAmb'))
if uid==10002:
 assert 'INSTABOX_API_KEY' not in os.environ
 assert open(sys.argv[4],'rb').read()==b'D'*60
 try:
  open(sys.argv[2],'rb')
 except PermissionError:
  pass
 else:
  raise AssertionError('connector read custody spool')
else:
 assert 'INSTABOX_API_KEY' in os.environ
 assert 'TUNNEL_TOKEN' not in os.environ
 for target in ('/proc/'+sys.argv[3]+'/environ', '/proc/'+sys.argv[3]+'/fd/'+sys.argv[4], sys.argv[2]):
  try:
   open(target,'rb')
  except (PermissionError,FileNotFoundError):
   pass
  else:
   raise AssertionError('transport read connector secret')
print('isolated',flush=True)
sys.stdin.buffer.read(1)
"""


class StaticContract(unittest.TestCase):
    def test_command_references_token_descriptor_only_and_uses_quic(self):
        c = S.connector_command(9)
        self.assertIn("/proc/self/fd/9", c)
        self.assertNotIn("--token", c)
        self.assertIn("quic", c)
        self.assertIn("127.0.0.1:20241", c)
        self.assertNotIn("http2", c)

    def test_app_child_defines_positive_allowlist(self):
        r = S.app_env({"INSTABOX_API_KEY": DUMMY, "TUNNEL_TOKEN": "fixture", "LD_PRELOAD": "fixture", "HOME": "/other"})
        self.assertEqual(r, S.BASE | {"INSTABOX_API_KEY": DUMMY})

    def test_drop_uses_explicit_non_root_roles_no_regain(self):
        for uid in (S.TRANSPORT, S.CONNECTOR, S.MONITOR):
            c = S.role_command(uid, ["fixture"])
            self.assertEqual(c[1:5], ["--reuid", str(uid), "--regid", str(uid)])
            self.assertIn("--no-new-privs", c)
            self.assertIn("--bounding-set=-all", c)
        with self.assertRaises(ValueError):
            S.role_command(0, ["fixture"])


@unittest.skipUnless(os.environ.get("VAULT_TEST_NATIVE_ISOLATION") == "1", "requires isolated native Docker test")
class NativeIsolation(unittest.TestCase):
    def test_actual_two_uids_sealed_token_and_monitor(self):
        self.assertEqual(os.geteuid(), 0)
        self.assertTrue(S.checked_tmpfs(S.TOKEN_ROOT))
        fd = os.open(Path(S.TOKEN_ROOT) / S.TOKEN_NAME, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
        os.write(fd, DUMMY.encode())
        os.close(fd)
        mem = S.read_token()
        self.addCleanup(os.close, mem)
        self.assertFalse((Path(S.TOKEN_ROOT) / S.TOKEN_NAME).exists())
        self.assertEqual(fcntl.fcntl(mem, fcntl.F_GET_SEALS) & 15, 15)
        with tempfile.TemporaryDirectory(dir=S.TOKEN_ROOT) as root:
            spool = str(Path(root) / "fixture")
            Path(spool).write_text("dummy ciphertext", encoding="ascii")
            # Transport may read the ciphertext; sibling connector cannot traverse.
            os.chown(spool, S.TRANSPORT, S.TRANSPORT)
            os.chown(root, S.TRANSPORT, S.TRANSPORT)
            connector = subprocess.Popen(
                S.role_command(S.CONNECTOR, [sys.executable, "-I", "-B", "-c", LEAF, str(S.CONNECTOR), spool, "unused", f"/proc/self/fd/{mem}"]),
                env=S.BASE, pass_fds=(mem,), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                self.assertTrue(select.select([connector.stdout], [], [], 5)[0])
                self.assertEqual(connector.stdout.readline(), b"isolated\n")
                transport = subprocess.Popen(
                    S.role_command(S.TRANSPORT, [
                        sys.executable, "-I", "-B", "-c", LEAF, str(S.TRANSPORT),
                        str(Path(S.TOKEN_ROOT) / S.TOKEN_NAME), str(connector.pid), str(mem),
                    ]),
                    env=S.BASE | {"INSTABOX_API_KEY": DUMMY}, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                got, err = transport.communicate(b"x", timeout=10)
                self.assertEqual((transport.returncode, got), (0, b"isolated\n"), err.decode())
            finally:
                _, err = connector.communicate(b"x", timeout=10)
                os.chown(root, 0, 0)
                self.assertEqual(connector.returncode, 0, err.decode())
        pid = os.fork()
        if pid == 0:
            try:
                S.drop_monitor()
                os._exit(0)
            except BaseException:
                os._exit(1)
        self.assertEqual(os.waitpid(pid, 0)[1], 0)


if __name__ == "__main__":
    unittest.main()
