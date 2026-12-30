import contextlib
import io
import json
import os
import unittest
import urllib.error
from unittest.mock import MagicMock
from unittest.mock import patch

import ops_notify


class OpsNotifyHTTPErrorTests(unittest.TestCase):
    def test_http_error_logs_status_without_echoing_response_or_token(self):
        test_token = "unit-value"

        for status in (400, 403, 404):
            with self.subTest(status=status):
                error = urllib.error.HTTPError(
                    "https://ops.example/events",
                    status,
                    "private response detail",
                    {},
                    None,
                )
                with (
                    patch(
                        "ops_notify._clean",
                        side_effect=["https://ops.example/events", test_token],
                    ),
                    patch("ops_notify.urllib.request.urlopen", side_effect=error) as urlopen,
                    patch("ops_notify.time.sleep"),
                    contextlib.redirect_stderr(io.StringIO()) as stderr,
                ):
                    self.assertFalse(
                        ops_notify.send_event({"event_id": "test-event"})
                    )

                self.assertEqual(
                    stderr.getvalue().strip(),
                    f"Operational event delivery failed after 1 attempt(s): HTTP {status}",
                )
                self.assertNotIn("private response detail", stderr.getvalue())
                self.assertNotIn(test_token, stderr.getvalue())
                expected_attempts = 3 if status in {408, 425, 429, 500, 502, 503, 504} else 1
                self.assertEqual(urlopen.call_count, expected_attempts)

    def test_transient_failure_retries_identical_event_once_and_then_succeeds(self):
        unavailable = urllib.error.HTTPError(
            "https://ops.example/events", 503, "private", {}, None
        )
        accepted = MagicMock()
        accepted.status = 202
        accepted.__enter__.return_value = accepted
        with (
            patch(
                "ops_notify._clean",
                side_effect=["https://ops.example/events", "unit-value"],
            ),
            patch(
                "ops_notify.urllib.request.urlopen",
                side_effect=[unavailable, accepted],
            ) as send,
            patch("ops_notify.time.sleep") as sleep,
        ):
            result = ops_notify.send_event({"event_id": "retry-stable-1"})

        self.assertTrue(result)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(
            send.call_args_list[0].args[0].data,
            send.call_args_list[1].args[0].data,
        )
        sleep.assert_called_once_with(0.25)

    def test_forbidden_is_not_retried(self):
        forbidden = urllib.error.HTTPError(
            "https://ops.example/events", 403, "private", {}, None
        )
        with (
            patch(
                "ops_notify._clean",
                side_effect=["https://ops.example/events", "unit-value"],
            ),
            patch("ops_notify.urllib.request.urlopen", side_effect=forbidden) as send,
            patch("ops_notify.time.sleep") as sleep,
        ):
            self.assertFalse(ops_notify.send_event({"event_id": "forbidden-1"}))
        send.assert_called_once()
        sleep.assert_not_called()



class SageRepositoryPublisherTests(unittest.TestCase):
    SERVICE = "HIVE"
    def event(self, **changes):
        return {
            "event_id": f"github:Jonathan-Harris1975/{self.SERVICE}:11:1",
            "source": "github_actions", "service": self.SERVICE,
            "event_type": "ci_failed", "severity": "critical",
            "title": "private provider text", "summary": "private details",
            "release_id": "a" * 40, "url": "https://example.com/private?token=secret",
            "details": {"raw": "private", "serviceReference": "do-not-send"}, **changes,
        }

    def send(self, event, *, status=202, receipt=None, raw=None, extra_env=None, error=None):
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.status = status
        response.read.return_value = raw if raw is not None else json.dumps(receipt if receipt is not None else {
            "ok": True, "accepted": True, "persisted": True,
            "event": {"event_id": event["event_id"]},
        }).encode()
        if error is not None:
            opener.open.side_effect = error
        env = {"OPS_EVENT_GITHUB_SAGE_ENABLED": "true", "OPS_EVENT_GITHUB_TOKEN": "g" * 43,
               "OPS_ALERT_WEBHOOK_URL": "https://legacy.example/events", "OPS_ALERT_WEBHOOK_TOKEN": "legacy-token",
               "GITHUB_RUN_ID": "11", "GITHUB_RUN_ATTEMPT": "1"}
        env.update(extra_env or {})
        with patch.dict(os.environ, env, clear=True), patch("ops_notify.urllib.request.build_opener", return_value=opener) as build, patch("ops_notify.urllib.request.urlopen") as legacy:
            result = ops_notify.send_event(event)
            legacy.assert_not_called()
        return result, opener, build

    def test_sage_fixed_endpoint_exact_identity_and_bounded_projection(self):
        result, opener, build = self.send(self.event())
        self.assertTrue(result)
        self.assertIsInstance(build.call_args.args[0], ops_notify._NoRedirect)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://sage.jonathan-harris.online/v1/ops/events")
        self.assertEqual(request.get_header("Authorization"), "Bearer " + "g" * 43)
        payload = json.loads(request.data)
        self.assertEqual(payload["event_id"], self.event()["event_id"])
        self.assertEqual(payload["service"], self.SERVICE)
        self.assertEqual(payload["url"], f"https://github.com/Jonathan-Harris1975/{self.SERVICE}/actions/runs/11")
        self.assertEqual(payload["status"], "failed")
        self.assertNotIn("private", request.data.decode())
        self.assertNotIn("legacy-token", request.data.decode())
        self.assertNotIn("do-not-send", request.data.decode())
        opener.open.assert_called_once()

    def test_only_exact_durable_202_is_success(self):
        good = {"ok": True, "accepted": True, "persisted": True, "event": {"event_id": self.event()["event_id"]}}
        for status, receipt, raw in [
            (200, good, None), (202, {**good, "persisted": False}, None),
            (202, {**good, "accepted": 1}, None), (202, {**good, "event": {"event_id": "other"}}, None),
            (202, good, b"not JSON"), (202, good, b"x" * 8193),
        ]:
            with self.subTest(status=status, receipt=receipt):
                result, opener, _ = self.send(self.event(), status=status, receipt=receipt, raw=raw)
                self.assertFalse(result)
                opener.open.assert_called_once()

    def test_foreign_scope_or_missing_key_is_held_without_transport(self):
        for event, env in [(self.event(service="AIMS"), {}), (self.event(source="aims_runtime"), {}),
                           (self.event(event_id="github:Jonathan-Harris1975/MAST:11:1"), {}),
                           (self.event(event_type="arbitrary_repair"), {}),
                           (self.event(), {"OPS_EVENT_GITHUB_TOKEN": ""})]:
            with self.subTest(event=event, env=env):
                result, opener, build = self.send(event, extra_env=env)
                self.assertFalse(result)
                build.assert_not_called()
                opener.open.assert_not_called()

    def test_redirects_and_ambiguous_transport_never_retried(self):
        self.assertIsNone(ops_notify._NoRedirect().redirect_request(None, None, 302, None, {}, "https://other.example"))
        result, opener, _ = self.send(self.event(), error=urllib.error.URLError("private-error"))
        self.assertFalse(result)
        opener.open.assert_called_once()

    def test_hive_special_event_ids_and_statuses_match_sage(self):
        uuid = "12345678-1234-1234-1234-123456789abc"
        for event_type, source, event_id, status in [
            ("weekend_orchestration_hold", "github_actions", "github:Jonathan-Harris1975/HIVE:weekend:12:1", "open"),
            ("kilo_repair_handoff_failed", "github_actions", "hive-kilo-repair:13", "open"),
            ("deployment_failed", "koyeb_deployment_watcher", f"koyeb:HIVE:{uuid}", "failed"),
            ("deployment_sustained_degradation", "koyeb_deployment_watcher", f"koyeb:HIVE:{uuid}", "failed"),
            ("deployment_watch_timeout", "koyeb_deployment_watcher", "koyeb:HIVE:timeout:14", "failed"),
        ]:
            with self.subTest(event_type=event_type):
                event = self.event(event_type=event_type, source=source, event_id=event_id)
                result, opener, _ = self.send(event)
                self.assertTrue(result)
                p = json.loads(opener.open.call_args.args[0].data)
                self.assertEqual(p["event_id"], event_id)
                self.assertEqual(p["status"], status)
                self.assertEqual(p["source"], source)
        result, opener, _ = self.send(self.event(event_type="weekend_orchestration_hold"))
        self.assertFalse(result)
        opener.open.assert_not_called()


if __name__ == "__main__":
    unittest.main()
