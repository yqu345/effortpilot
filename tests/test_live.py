"""Live routing, using synthetic requests, in-memory observations and temporary evidence."""

import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from effortpilot.cost import Cost
from effortpilot.live import Live
from effortpilot.meter import Observation, StreamMeter
from effortpilot.router import Router


UPSTREAM = "https://example.invalid/v1"
MODEL = "demo-model"


class LiveTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(Path, "home", return_value=self.root))
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("unexpected network")))
        self.live = Live(Router(), UPSTREAM, root=self.root, model=MODEL)
        self.scope = self.live.scope()

    def test_discover_codex_catalog_and_restrict_manual_profiles(self):
        changes = []
        router = Router(models={"custom": {"levels": ["low", "medium"]}})
        live = Live(router, UPSTREAM, model="custom", on_change=lambda *args: changes.append(args))
        catalog = {"models": [
            {"slug": "custom", "supported_reasoning_levels": [{"effort": "high"}, {"effort": "low"}]},
            {"slug": "other", "supported_reasoning_efforts": ["high", "unknown", "low", "high"]},
            {"slug": "not a model", "reasoning_efforts": ["high"]},
        ]}
        live.discover(self.scope, json.dumps(catalog).encode())
        self.assertEqual(live.status()["levels"], ["low"])
        self.assertEqual(changes[-1][1]["levels"], ["low"])
        self.assertEqual(live.report(self.scope, "responses", "other")["levels"], ["low", "high"])
        self.assertNotIn("not a model", live.advertised[self.scope])
        for invalid in (b"bad", b"[]", b'{"models":[null,{}]}'):
            live.discover(self.scope, invalid)
        self.assertEqual(live.status()["levels"], ["low"])

    def test_gateway_model_discovery_and_account_evidence_are_isolated(self):
        a = self.live.scope({"Authorization": "Bearer synthetic-A"})
        b = self.live.scope({"Authorization": "Bearer synthetic-B"})
        self.assertNotEqual(a, b)
        self.live.discover(a, b'{"data":[{"id":"custom","reasoning_efforts":["high"]}]}')
        self.assertEqual(self.live.report(a, "chat", "custom")["levels"], ["high"])
        self.assertEqual(self.live.report(b, "chat", "custom")["levels"], [])
        first = self.live.begin(a, "responses", MODEL, "low")
        second = self.live.begin(b, "responses", MODEL, "high")
        self.live.finish(first, Observation(completed=True, effort="low"), 200)
        self.assertEqual(self.live.status(a)["verified_levels"], ["low"])
        self.assertEqual(self.live.status(b)["phase"], "sending")
        self.assertEqual(self.live.report(a, "chat", MODEL)["verified_levels"], [])
        self.live.finish(second, Observation(completed=True, effort="high"), 200)
        self.assertEqual(self.live.status(b)["verified_levels"], ["high"])
        self.assertEqual(self.live.status(a)["requested"], "low")

    def test_out_of_order_completions_cannot_replace_latest_request(self):
        ready, release = threading.Event(), threading.Event()

        def slow_request():
            first = self.live.begin(self.scope, "responses", MODEL, "low")
            ready.set()
            if not release.wait(5):
                raise TimeoutError
            return self.live.finish(first, Observation(), 500)

        with ThreadPoolExecutor(max_workers=2) as pool:
            older = pool.submit(slow_request)
            try:
                self.assertTrue(ready.wait(5))
                second = self.live.begin(self.scope, "responses", MODEL, "high")
                self.assertEqual(self.live.status()["active"], 2)
                new = Observation(completed=True, effort="high", output_tokens=22)
                pool.submit(self.live.finish, second, new, 200).result(timeout=5)
                self.assertEqual(self.live.status()["active"], 1)
            finally:
                release.set()
            self.assertEqual(older.result(timeout=5)["phase"], "failed")
        status = self.live.status()
        self.assertEqual(status["active"], 0)
        self.assertEqual(status["sequence"], second.number)
        self.assertEqual(status["output_tokens"], 22)
        self.assertEqual(status["phase"], "done")

    def test_default_multiplier_does_not_imply_a_known_usd_cost(self):
        body = {"model": MODEL, "input": "你好"}
        _, choice, ticket = self.live.route(body, "responses", True, self.scope)
        self.assertEqual(choice.multiplier, 1.0)
        self.assertEqual(self.live.status()["multiplier"], 1.0)
        result = self.live.finish(ticket, Observation(completed=True), 200)
        self.assertIsNone(result["usd"])
        self.assertEqual(result["cost_source"], "unknown")
        self.assertFalse(result["confirmed"])
        self.assertEqual(result["unconfirmed"], ["low"])

    def test_remapping_and_rejection_constrain_next_request(self):
        body = {"model": MODEL, "input": "Design a distributed system"}

        def route():
            updated, _, ticket = self.live.route(body, "responses", True, self.scope)
            self.assertEqual(updated["reasoning"]["effort"], ticket.requested)
            return ticket

        first = route()
        self.assertEqual(first.requested, "high")
        result = self.live.finish(first, Observation(completed=True, effort="medium"), 200)
        self.assertEqual(result["remapped"], {"high": "medium"})
        self.assertEqual(result["verified_levels"], [])
        second = route()
        self.assertEqual(second.requested, "medium")
        failure = Observation(rejected_effort=True, allowed_levels=("low",))
        self.live.finish(second, failure, 422)
        third = route()
        self.assertEqual(third.requested, "low")
        self.live.finish(third, Observation(completed=True, effort="low"), 200)
        self.assertEqual(self.live.status()["verified_levels"], ["low"])
        self.assertNotIn("reasoning", body)

    def test_known_empty_levels_omit_only_the_managed_effort(self):
        self.live.discover(self.scope, b'{"data":[{"id":"demo-model","reasoning_efforts":[]}]}')
        body = {"model": MODEL, "input": "hi", "reasoning": {"effort": "high", "summary": "auto"}}
        updated, _, ticket = self.live.route(body, "responses", True, self.scope)
        self.assertEqual(updated["reasoning"], {"summary": "auto"})
        self.assertIsNone(ticket.requested)
        self.live.finish(ticket, Observation(completed=True), 200)
        updated, _, ticket = self.live.route(body, "responses", False, self.scope)
        self.assertEqual(updated, body)
        self.assertEqual(ticket.requested, "high")
        self.live.finish(ticket, Observation(completed=True), 200)

    @patch("effortpilot.live.quote", return_value=Cost("0.0012", "estimate"))
    @patch("effortpilot.live.channel", return_value="gateway-a")
    def test_cost_uses_only_matching_model_and_channel(self, channel, quote):
        live = Live(Router(), UPSTREAM, root=self.root, model=MODEL, cc=self.root)
        obs = Observation(model=MODEL, completed=True, effort="medium", input_tokens=120,
                          output_tokens=24, cached_tokens=40, cache_write_tokens=3,
                          service_tier="priority")
        ticket = live.begin(live.scope(), "responses", MODEL, "medium")
        result = live.finish(ticket, obs, 200)
        self.assertEqual((result["usd"], result["cost_source"]), ("0.0012", "estimate"))
        self.assertEqual(quote.call_args.args, (self.root, MODEL, 120, 24, 40, ticket.started))
        self.assertEqual(quote.call_args.kwargs["service_tier"], "priority")
        self.assertEqual(quote.call_args.kwargs["cache_write_tokens"], 3)
        ticket = live.begin(live.scope(), "responses", MODEL, "high")
        channel.return_value = "gateway-b"
        result = live.finish(ticket, obs, 200)
        self.assertFalse(result["confirmed"])
        self.assertIsNone(result["usd"])
        self.assertEqual(live.report("gateway-a", "responses", MODEL)["remapped"], {})
        self.assertEqual(live.report("gateway-b", "responses", MODEL)["verified_levels"], [])
        quote.assert_called_once()

    @patch("effortpilot.live.quote")
    @patch("effortpilot.live.channel", return_value="gateway-a")
    def test_different_response_model_is_not_confirmation(self, channel, quote):
        live = Live(Router(), UPSTREAM, root=self.root, model=MODEL, cc=self.root)
        ticket = live.begin(live.scope(), "responses", MODEL, "high")
        result = live.finish(ticket, Observation(model="other", completed=True, effort="high"), 200)
        self.assertTrue(result["completed"])
        self.assertEqual(result["response_model"], "other")
        self.assertFalse(result["confirmed"])
        self.assertEqual(result["verified_levels"], [])
        self.assertEqual(live.evidence.rows, {})
        quote.assert_not_called()

    def test_prompts_output_and_headers_are_absent_from_status_and_disk(self):
        scope = self.live.scope({"Authorization": "Bearer marker-auth", "OpenAI-Project": "marker-project"})
        body = {"model": MODEL, "messages": [{"role": "user", "content": "marker-input"}]}
        _, _, ticket = self.live.route(body, "chat", True, scope)
        meter = StreamMeter("application/json")
        meter.feed(json.dumps({
            "object": "chat.completion", "model": MODEL, "reasoning_effort": ticket.requested,
            "choices": [{"message": {"content": "marker-output"}, "finish_reason": "stop"}],
        }).encode())
        result = self.live.finish(ticket, meter.finish(), 200)
        self.assertTrue(result["confirmed"])
        snapshot = json.dumps([result, self.live.status(scope), self.live.latest, self.live.display,
                               self.live.evidence.rows, vars(ticket)])
        self.assertNotIn("marker-", snapshot)
        self.assertNotIn("marker-", (self.root / "evidence.json").read_text(encoding="utf-8"))
