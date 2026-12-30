import asyncio
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import transport_service as service

OBJ = "c" * 32
TOKEN = b"Bearer " + b"a" * 43
DATA = b"\x84synthetic-opaque-ciphertext"
DIGEST = hashlib.sha256(DATA).hexdigest()
STORE = b"/v1/objects/" + OBJ.encode()
RESTORE = STORE + b"/restore"


class PackagedTransportConfig(unittest.TestCase):
    def test_private_packaged_defaults_keep_explicit_paths_and_fail_closed(self):
        fake = {
            "HIVE_INSTABOX_TRANSPORT_ENABLED": "1",
            "HIVE_VAULT_TRANSPORT_CALLER_TOKEN": "a" * 64,
            "INSTABOX_API_KEY": "ibk_" + "b" * 32,
            "HIVE_INSTABOX_MACHINE": "m_fixturemachine12345",
        }
        with tempfile.TemporaryDirectory() as container:
            root = Path(container)
            spool, state, cli = root / "spool", root / "state", root / "cli"
            spool.mkdir(mode=0o700)
            state.mkdir(mode=0o700)
            cli.write_text("fixture")
            cli.chmod(0o700)
            with patch.object(service, "PACKAGED_SPOOL", str(spool)), \
                 patch.object(service, "PACKAGED_STATE", str(state)), \
                 patch.object(service.transport, "CLI", str(cli)):
                config = service.Config.from_env(fake)
                self.assertIsNotNone(config)
                self.assertEqual((config.root, config.state), (spool, state))
                self.assertIsNone(service.Config.from_env({**fake, "INSTABOX_API_KEY": ""}))
                self.assertIsNone(service.Config.from_env({
                    **fake, "HIVE_INSTABOX_TRANSPORT_HOME": str(spool)
                }))
                state.chmod(0o755)
                self.assertIsNone(service.Config.from_env(fake))
                state.chmod(0o700)
                self.assertIsNone(service.Config.from_env({
                    **fake, "HIVE_VAULT_TRANSPORT_SERVICE_SPOOL": str(root / "absent")
                }))


class TransportApp(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.stage = root / "stage"
        self.stage.mkdir(mode=0o700)
        self.state = root / "state"
        self.state.mkdir(mode=0o700)
        self.config = service.Config(TOKEN, self.stage, self.state, "m_fixturemachine12345", "dummy")
        self.app = service.Service(self.config, self.adapter)
        self.calls = []
        self.vault = {}

    async def adapter(self, cfg, stage, restore, descriptor):
        self.assertEqual(cfg, self.config)
        self.assertTrue(stage.is_relative_to(self.stage))
        info = json.loads(descriptor)
        file = stage / (info["object_id"] + ".gpg")
        self.calls.append((restore, info))
        if restore:
            file.write_bytes(self.vault[info["object_id"]])
            file.chmod(0o600)
        else:
            presented = file.read_bytes()
            if info["object_id"] in self.vault and self.vault[info["object_id"]] != presented:
                raise ValueError("already stored differently")
            self.vault[info["object_id"]] = presented
        return {**info, "status": "restored_internal" if restore else "stored"}

    def headers(self, store=True, payload=DATA, token=TOKEN):
        n = str(len(payload)).encode()
        headers = [(b"authorization", token),
                   (b"x-vault-sha256", hashlib.sha256(payload).hexdigest().encode()),
                   (b"x-vault-size", n)]
        if store:
            headers += [(b"content-type", b"application/octet-stream"), (b"content-length", n)]
        return headers

    async def call(self, path=STORE, method="PUT", headers=None, chunks=None, query=b"", receive=None, app=None):
        if headers is None:
            headers = self.headers(store=method == "PUT")
        if chunks is None:
            chunks = [DATA] if method == "PUT" else [b""]
        responses = []
        if receive is None:
            events = iter([{"type": "http.request", "body": p, "more_body": i < len(chunks) - 1}
                           for i, p in enumerate(chunks)])

            async def receive():
                return next(events)

        async def send(event):
            responses.append(event)

        await (app or self.app)({"type": "http", "method": method,
                                 "raw_path": path, "query_string": query,
                                 "headers": headers}, receive, send)
        return responses[0]["status"], dict(responses[0]["headers"]), responses[1]["body"]

    async def test_exact_store_replay_and_restore(self):
        code, _, raw = await self.call(chunks=[DATA[:1], DATA[1:]])
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw), dict(object_id=OBJ, sha256=DIGEST,
                                              size_bytes=len(DATA), status="stored"))
        self.assertEqual((await self.call())[0], 200)
        code, headers, raw = await self.call(path=RESTORE, method="POST")
        self.assertEqual(code, 200)
        self.assertEqual(raw, DATA)
        self.assertEqual(headers[b"x-vault-sha256"], DIGEST.encode())
        self.assertEqual(headers[b"cache-control"], b"no-store")
        self.assertNotIn(b"content-disposition", headers)
        self.assertEqual(list(self.stage.iterdir()), [])

    async def test_unauthenticated_never_calls_body_decoder_or_provider(self):
        async def blocked():
            raise AssertionError("read untrusted body")
        for bad in (b"", b"Bearer invalid"):
            for path, method in ((STORE, "PUT"), (RESTORE, "POST")):
                self.assertEqual((await self.call(path=path, method=method,
                    headers=self.headers(store=method == "PUT", token=bad), receive=blocked))[0], 401)
        self.assertEqual(self.calls, [])

    async def test_wrong_hash_truncated_oversized_and_non_cipher(self):
        for chunks, status in (([b"X" + DATA[1:]], 400), ([DATA[:-1]], 400), ([DATA + b"X"], 413)):
            self.assertEqual((await self.call(chunks=chunks))[0], status)
        self.assertEqual((await self.call(headers=self.headers(payload=b"plain"), chunks=[b"plain"]))[0], 400)
        self.assertEqual(self.calls, [])

    async def test_reject_ambiguous_requests(self):
        h = self.headers()
        for extra in ((b"authorization", TOKEN), (b"content-length", b"0"),
                      (b"transfer-encoding", b"chunked"), (b"range", b"bytes=0-1")):
            self.assertEqual((await self.call(headers=[*h, extra]))[0], 400)
        self.assertEqual((await self.call(path=b"/v1/objects/../vault"))[0], 404)
        self.assertEqual((await self.call(path=STORE, query=b"source=oops"))[0], 404)
        self.assertEqual((await self.call(path=STORE, method="GET"))[0], 405)
        self.assertEqual((await self.call(path=RESTORE, method="POST", chunks=[DATA]))[0], 413)
        self.assertEqual(self.calls, [])

    async def test_disable_and_health_do_not_touch_provider(self):
        self.assertEqual((await self.call(app=service.Service(None)))[0], 503)
        code, _, payload = await self.call(path=b"/readyz", method="GET")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(payload), {"configured": True})
        self.assertEqual(self.calls, [])

    async def test_busy_request_is_not_queued(self):
        go = asyncio.Event()
        reached = asyncio.Event()

        async def slow(*args):
            reached.set()
            await go.wait()
            return await self.adapter(*args)

        self.app.adapter = slow
        first = asyncio.create_task(self.call())
        try:
            await reached.wait()
            self.assertEqual((await self.call())[0], 429)
        finally:
            go.set()
            self.assertEqual((await first)[0], 200)

    async def test_body_deadline_and_disconnect(self):
        async def stalls():
            await asyncio.sleep(1)
        with patch.object(service, "BODY_TIMEOUT", 0.005):
            self.assertEqual((await self.call(receive=stalls))[0], 408)
        async def closed():
            return {"type": "http.disconnect"}
        self.assertEqual((await self.call(receive=closed))[0], 400)
        self.assertEqual(self.calls, [])
        self.assertEqual(list(self.stage.iterdir()), [])

    async def test_conflict_returns_unavailable_without_overwriting(self):
        self.assertEqual((await self.call())[0], 200)
        other = DATA[:-1] + b"X"
        self.assertEqual((await self.call(headers=self.headers(payload=other), chunks=[other]))[0], 503)
        self.assertEqual(self.vault[OBJ], DATA)

    async def test_modified_restore_never_releases_bytes(self):
        self.assertEqual((await self.call())[0], 200)
        self.vault[OBJ] = DATA[:-1] + b"X"
        code, _, payload = await self.call(path=RESTORE, method="POST")
        self.assertEqual(code, 503)
        self.assertNotIn(self.vault[OBJ], payload)
        self.assertEqual(list(self.stage.iterdir()), [])

    async def test_no_secret_logging_on_adapter_failure(self):
        async def fails(*_):
            raise ValueError("sensitive-test-marker")
        self.app.adapter = fails
        code, _, payload = await self.call()
        self.assertEqual(code, 503)
        self.assertNotIn(b"sensitive-test-marker", payload)


if __name__ == "__main__":
    unittest.main()
