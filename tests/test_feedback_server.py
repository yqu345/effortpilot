"""End-to-end feedback with two private, ephemeral loopback listeners per test."""

import json
import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from effortpilot import Router
from effortpilot.live import Live
from effortpilot.server import make_server


HOST = "127.0.0.1"
MODEL = "demo-model"
TASK = "Translate this: synthetic-prompt"
CALL = {"model": MODEL, "input": TASK, "stream": True}
CHECK = {"model": MODEL, "effort": "medium", "confirm_cost": True}
PROBE = {"X-EffortPilot-Probe": "synthetic-probe"}
ERROR = {"error": {"type": "invalid_request_error", "code": "unsupported_value",
                   "param": "reasoning.effort", "allowed_values": ["medium", "high"]}}


def stream(level, model=MODEL):
    response = {"model": model, "status": "completed", "reasoning": {"effort": level},
                "usage": {"input_tokens": 21, "output_tokens": 4,
                          "input_tokens_details": {"cached_tokens": 6}}}
    events = [{"type": "response.output_text.delta", "delta": "synthetic-reply"},
              {"type": "response.completed", "response": response}]
    return b"".join(b"data: " + json.dumps(event).encode() + b"\r\n\r\n" for event in events)


class FakeGateway(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.calls.append((self.command, self.path, self.headers, json.loads(raw) if raw else None))
        status, mime, payload = self.server.result
        self.send_response(status)
        self.send_header("Content-Type", mime)
        # A close-delimited body ensures the proxy finishes metering before EOF.
        self.end_headers()
        self.wfile.write(payload)

    do_POST = do_GET


class FeedbackServerTests(unittest.TestCase):
    def start(self, server):
        self.assertEqual(server.server_address[0], HOST)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        return server.server_port

    def connect(self, *, cc=False):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.gateway = HTTPServer((HOST, 0), FakeGateway)
        self.gateway.calls = []
        self.gateway.result = (200, "text/event-stream", stream("medium"))
        upstream = f"http://{HOST}:{self.start(self.gateway)}/v1"
        router = Router()
        live = Live(router, upstream, root=self.root, model=MODEL, cc=self.root if cc else None)
        self.proxy = make_server(router, port=0, upstream=upstream, live=live)
        self.proxy.probe_key = PROBE["X-EffortPilot-Probe"]
        self.port = self.start(self.proxy)

    def request(self, path, body=None, headers=None, expected=200):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json", **(headers or {})}
        with closing(HTTPConnection(HOST, self.port, timeout=5)) as conn:
            conn.request("GET" if data is None else "POST", path, data, headers)
            with conn.getresponse() as response:
                payload = response.read()
                self.assertEqual(response.status, expected, payload)
                if response.headers.get_content_type() == "application/json":
                    return json.loads(payload)
                return payload

    def preview(self, headers=None):
        return self.request("/preview", {"model": MODEL, "task": TASK}, headers)

    def test_sse_remap_updates_status_preview_and_next_call(self):
        self.connect()
        self.assertEqual(self.request("/status")["phase"], "ready")
        self.assertEqual(self.preview()["effort"], "low")
        self.gateway.result = (200, "text/event-stream; charset=utf-8", stream("high"))
        self.assertEqual(self.request("/v1/responses", CALL), stream("high"))
        status = self.request("/status")
        self.assertEqual((status["phase"], status["active"], status["status"]), ("done", 0, 200))
        self.assertEqual((status["requested"], status["reported"]), ("low", "high"))
        self.assertEqual((status["input_tokens"], status["output_tokens"], status["cached_tokens"]),
                         (21, 4, 6))
        self.assertEqual(status["remapped"], {"low": "high"})
        self.assertEqual(status["verified_levels"], [])
        self.assertEqual(self.preview()["effort"], "medium")
        self.gateway.result = (200, "text/event-stream", stream("medium"))
        self.request("/v1/responses", CALL)
        self.assertEqual([call[3]["reasoning"]["effort"] for call in self.gateway.calls], ["low", "medium"])
        self.assertEqual(self.request("/status")["verified_levels"], ["medium"])
        saved = (self.root / "evidence.json").read_text(encoding="utf-8")
        for text in ("synthetic-prompt", "synthetic-reply"):
            self.assertNotIn(text, json.dumps(status) + saved)

    def test_other_model_does_not_change_the_next_decision(self):
        self.connect()
        self.gateway.result = (200, "text/event-stream", stream("high", "different-model"))
        self.request("/v1/responses", CALL)
        status = self.request("/status")
        self.assertFalse(status["confirmed"])
        self.assertEqual(status["response_model"], "different-model")
        self.assertFalse(status["remapped"])
        self.assertEqual(self.preview()["effort"], "low")

    def test_rejection_returned_once_then_applied_only_to_future_calls(self):
        self.connect()
        self.gateway.result = (400, "application/json", json.dumps(ERROR).encode())
        self.assertEqual(self.request("/v1/responses", CALL, expected=400), ERROR)
        status = self.request("/status")
        self.assertEqual(status["phase"], "failed")
        self.assertEqual(status["rejected"], ["low"])
        self.assertEqual(status["levels"], ["medium", "high"])
        self.assertEqual(self.preview()["effort"], "medium")
        self.assertEqual(len(self.gateway.calls), 1)

    def test_non_validation_error_does_not_teach_new_levels_or_retry(self):
        self.connect()
        self.gateway.result = (429, "application/json", json.dumps(ERROR).encode())
        self.request("/v1/responses", CALL, expected=429)
        self.assertEqual(self.request("/status")["rejected"], [])
        self.assertEqual(self.preview()["effort"], "low")
        self.assertEqual(len(self.gateway.calls), 1)

    def test_unsupported_parameter_disables_all_levels_for_this_endpoint(self):
        self.connect()
        self.proxy.override = True
        error = {"error": {"code": "unsupported_parameter", "param": "reasoning.effort"}}
        self.gateway.result = (400, "application/json", json.dumps(error).encode())
        self.request("/v1/responses", CALL, expected=400)
        status = self.request("/status")
        self.assertEqual(status["levels"], [])
        self.assertTrue(status["unsupported_parameter"])
        self.gateway.result = (200, "text/event-stream", stream("medium"))
        self.request("/v1/responses", dict(CALL, reasoning={"effort": "xhigh", "summary": "auto"}))
        self.assertEqual(self.gateway.calls[-1][3]["reasoning"], {"summary": "auto"})
        self.assertEqual(len(self.gateway.calls), 2)
        self.assertIsNone(self.preview()["effort"])

    def test_model_discovery_is_limited_to_the_requesting_account(self):
        self.connect()
        catalog = {"data": [{"id": MODEL, "supported_reasoning_efforts": ["high", "invalid"]}]}
        self.gateway.result = (200, "application/json", json.dumps(catalog).encode())
        account = {"Authorization": "Bearer account-a"}
        self.assertEqual(self.request("/v1/models", headers=account), catalog)
        self.assertEqual(self.preview(account)["levels"], ["high"])
        self.assertEqual(self.preview(account)["effort"], "high")
        self.assertEqual(self.preview({"Authorization": "Bearer account-b"})["effort"], "low")
        self.assertEqual(len(self.gateway.calls), 1)
        method, path, headers, body = self.gateway.calls[0]
        self.assertEqual((method, path, body), ("GET", "/v1/models", None))
        self.assertEqual(headers["Authorization"], account["Authorization"])

    def test_probe_disabled_without_cc_switch(self):
        self.connect()
        self.request("/probe", CHECK, PROBE, expected=403)
        self.assertEqual(self.gateway.calls, [])

    def test_probe_requires_local_key_confirmation_and_exact_scope(self):
        self.connect(cc=True)
        for headers in ({}, {"X-EffortPilot-Probe": "different"}):
            self.request("/probe", CHECK, headers, expected=403)
        for data in ({"model": MODEL, "effort": "medium"}, {**CHECK, "confirm_cost": 1},
                     {**CHECK, "confirm_cost": False}, {**CHECK, "model": "other"},
                     {**CHECK, "input": "alternate"}, {**CHECK, "effort": "ultra"}):
            self.request("/probe", data, PROBE, expected=400)
        del self.proxy.probe_key
        self.request("/probe", CHECK, PROBE, expected=403)
        self.assertEqual(self.gateway.calls, [])

    def test_probe_rejection_returns_sanitized_summary_without_retry(self):
        self.connect(cc=True)
        error = {"error": {**ERROR["error"], "message": "synthetic-provider-diagnostic"}}
        self.gateway.result = (422, "application/json", json.dumps(error).encode())
        result = self.request("/probe", {**CHECK, "effort": "low"}, PROBE)
        self.assertEqual(result["status"], 422)
        self.assertTrue(result["rejected_effort"])
        self.assertFalse(result["completed"])
        self.assertIsNone(result["reported"])
        self.assertNotIn("synthetic-provider-diagnostic", json.dumps(result))
        self.assertEqual(self.request("/status")["levels"], ["medium", "high"])
        self.assertEqual(len(self.gateway.calls), 1)

    def test_probe_is_one_fixed_bounded_call_without_incoming_credentials(self):
        self.connect(cc=True)
        headers = {**PROBE, "Authorization": "Bearer synthetic-key", "Cookie": "synthetic-cookie",
                   "OpenAI-Project": "test", "ChatGPT-Account-Id": "test", "Session-Id": "test"}
        result = self.request("/probe", CHECK, headers)
        self.assertEqual(len(self.gateway.calls), 1)
        method, path, forwarded, body = self.gateway.calls[0]
        self.assertEqual((method, path), ("POST", "/v1/responses"))
        for field in headers:
            self.assertNotIn(field, forwarded)
        self.assertEqual(forwarded["Accept"], "text/event-stream")
        self.assertEqual(body, {
            "model": MODEL, "reasoning": {"effort": "medium"}, "max_output_tokens": 96,
            "stream": True, "store": False,
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "Reply only OK."}]}],
        })
        self.assertEqual(result, {
            "requested": "medium", "reported": "medium", "completed": True, "status": 200,
            "rejected_effort": False, "input_tokens": 21, "output_tokens": 4,
            "usd": None, "cost_source": "unknown",
        })
        self.assertEqual(self.request("/status")["verified_levels"], ["medium"])
