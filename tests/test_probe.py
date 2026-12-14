"""Synthetic installation and in-memory HTTP responses. No sockets or real API keys."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from effortpilot import codex, probe


def reply(data, status=200):
    message = MagicMock()
    message.__enter__.return_value = message
    message.status = status
    message.read.return_value = json.dumps(data).encode()
    return message


def summary(level, status=200, **extra):
    data = dict(requested=level, reported=level if status == 200 else None,
                completed=status == 200, status=status, input_tokens=12, output_tokens=3,
                usd="0.003", cost_source="estimate", rejected_effort=False)
    return reply({**data, **extra})


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.current = self.root / "config.toml"
        self.backup = self.root / "original.toml"
        self.key = self.root / "probe.key"
        self.state = dict(instance="test", port=18765, provider="custom",
                          local="http://127.0.0.1:18765/v1", upstream="http://127.0.0.1:15721/v1",
                          config=str(self.current), backup=str(self.backup))
        self.save()
        self.live = dict(instance="test", model="demo-model", candidates=["low", "high"])
        self.get = self.enterContext(patch.object(codex, "HTTPConnection"))
        self.post = self.enterContext(patch.object(probe, "HTTPConnection"))
        self.get.return_value.getresponse.side_effect = self.status

    def save(self):
        (self.root / "codex.json").write_text(json.dumps(self.state), encoding="utf-8")
        for path, field in ((self.current, "local"), (self.backup, "upstream")):
            path.write_text('model = "demo-model"\nmodel_provider = "custom"\n'
                            '[model_providers.custom]\nwire_api = "responses"\n'
                            f'base_url = "{self.state[field]}"\n', encoding="utf-8")

    def status(self):
        method, path = self.get.return_value.request.call_args.args
        self.assertEqual(method, "GET")
        self.assertIn(path, ("/health", "/status"))
        return reply(self.live if path == "/status" else {"instance": "test"})

    def run_confirmed(self, *responses):
        self.key.write_text("dummy-key", encoding="ascii")
        self.post.return_value.getresponse.side_effect = responses
        return probe.probe(self.root, True)

    def test_default_preview_needs_no_key_and_does_not_post(self):
        self.live["candidates"].append("low")
        for confirm in (False, "yes", 1):
            self.assertEqual(probe.probe(self.root, confirm), [
                dict(model="demo-model", candidates=["low", "high"], max_requests=2, confirmed=False)
            ])
        self.post.assert_not_called()
        self.assertFalse(self.key.exists())

    def test_single_ordered_probe_per_candidate_and_no_extra_output(self):
        levels = ["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]
        self.live["candidates"] = levels * 3
        levels = levels[:6]
        results = self.run_confirmed(*(summary(v, debug="dummy-key") for v in levels))
        self.assertEqual([r["requested"] for r in results], levels)
        self.assertNotIn("dummy-key", json.dumps(results))
        self.assertEqual(results[0]["usd"], "0.003")
        self.assertEqual(self.post.call_count, 6)
        for connection in self.post.call_args_list:
            self.assertEqual(connection.args, ("127.0.0.1", 18765))
        for call, level in zip(self.post.return_value.request.call_args_list, levels, strict=True):
            self.assertEqual(call.args, ("POST", "/probe"))
            self.assertEqual(json.loads(call.kwargs["body"]),
                             dict(model="demo-model", effort=level, confirm_cost=True))
            self.assertEqual(call.kwargs["headers"],
                             {"Content-Type": "application/json", "X-EffortPilot-Probe": "dummy-key"})

    def test_only_explicit_unsupported_level_continues_after_rejection(self):
        for flag in ("unsupported_parameter", "model_changed"):
            results = self.run_confirmed(summary("low", **{flag: True}), summary("high"))
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0]["stopped"])
        for status in (200, 400, 422):
            rejection = summary("low", status, completed=False, reported=None, rejected_effort=True)
            results = self.run_confirmed(rejection, summary("high"))
            self.assertTrue(results[0]["rejected_effort"])
            self.assertEqual(results[1]["reported"], "high")
        for status in (302, 400, 401, 403, 408, 422, 429, 503):
            with self.subTest(status=status):
                results = self.run_confirmed(summary("low", status))
                self.assertEqual(results[0]["status"], status)
                self.assertTrue(results[0]["stopped"])
        results = self.run_confirmed(summary("low"), TimeoutError("dummy-key"))
        self.assertTrue(results[0]["completed"])
        self.assertTrue(results[1]["stopped"])
        self.assertNotIn("dummy-key", json.dumps(results))

    def test_no_redirects_no_retries_or_untrusted_response_text(self):
        for response in (reply({}, 307), reply({"error": "dummy-key"}, 403), reply([]),
                         summary("high"), summary("low", completed=False),
                         summary("low", debug="x" * 9000), TimeoutError("dummy-key")):
            with self.subTest(response=response):
                self.post.reset_mock()
                results = self.run_confirmed(response)
                self.assertEqual(self.post.call_count, 1)
                self.assertTrue(results[0]["stopped"])
                self.assertNotIn("dummy-key", json.dumps(results))

    def test_only_original_loopback_responses_upstream(self):
        for address in ("https://example.invalid/v1", "http://localhost:15721/v1",
                        "http://127.0.0.1:18765/v1", "http://127.0.0.1:15721/other",
                        "http://dummy@127.0.0.1:15721/v1", "http://127.0.0.1:15721/v1?key=dummy"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                self.state["upstream"] = address
                self.save()
                probe.probe(self.root, True)
        self.get.assert_not_called()
        self.post.assert_not_called()

    def test_fail_closed_on_config_drift_and_stale_or_missing_status(self):
        for path, old, new in ((self.current, "18765", "18766"),
                               (self.backup, "15721", "15722"), (self.current, "responses", "chat")):
            self.save()
            path.write_text(path.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")
            with self.assertRaises(ValueError):
                self.run_confirmed()
        self.get.assert_not_called()
        self.save()
        for key, value in (("instance", "other"), ("model", "different"),
                           ("candidates", None), ("candidates", ["invalid"])):
            with patch.dict(self.live, {key: value}), self.assertRaises(ValueError):
                self.run_confirmed()
        self.key.unlink()
        with self.assertRaises(ValueError):
            probe.probe(self.root, True)
        self.get.return_value.getresponse.side_effect = [reply({"instance": "stale"})]
        with self.assertRaises(ValueError):
            self.run_confirmed()
        self.post.assert_not_called()
