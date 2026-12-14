"""Exercise public HTTP endpoints against real loopback sockets only."""

import json
import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from effortpilot import Router
from effortpilot.server import make_server


class ServerTests(unittest.TestCase):
    def start(self, server):
        self.assertEqual(server.server_address[0], "127.0.0.1")
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        return server.server_port

    def request(self, path, data=None, *, headers=None, first_event=None):
        headers = dict(headers or {})
        method = "GET" if data is None else "POST"
        if data is not None:
            headers.setdefault("Content-Type", "application/json")
            if not isinstance(data, bytes):
                data = json.dumps(data, ensure_ascii=False).encode()
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=6)) as conn:
            conn.request(method, path, data, headers)
            with conn.getresponse() as response:
                prefix = b""
                if first_event:
                    prefix = response.readline()
                    first_event.set()
                return response.status, response.headers, prefix + response.read()

    def test_local_page_health_and_preview(self):
        router = Router()
        self.port = self.start(make_server(router, port=0))
        status, headers, html = self.request("/")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get_content_type(), "text/html")
        self.assertIn(b"EffortPilot", html)
        status, headers, health = self.request("/health")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get_content_type(), "application/json")
        self.assertEqual(json.loads(health), {"ok": True, "proxy": False})
        data = {"model": "demo-model", "task": "实现一个简单的命令行程序", "multiplier": 2.5}
        origin = f"http://127.0.0.1:{self.port}"
        status, headers, result = self.request("/preview", data, headers={"Origin": origin})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get_content_type(), "application/json")
        expected = router.decide(**data).to_dict()
        self.assertEqual(json.loads(result), json.loads(json.dumps(expected)))

    def test_preview_rejects_invalid_inputs_and_foreign_origin(self):
        self.port = self.start(make_server(Router(), port=0))
        valid = {"model": "demo-model", "task": "hello", "multiplier": 1}
        for data, headers, expected in (
            (valid, {"Content-Type": "text/plain"}, 415),
            (b"{", {}, 400),
            ({**valid, "multiplier": -1}, {}, 400),
            (valid, {"Origin": "https://other.invalid"}, 403),
        ):
            with self.subTest(data=data, headers=headers):
                self.assertEqual(self.request("/preview", data, headers=headers)[0], expected)

    def test_no_upstream_means_no_proxy(self):
        self.port = self.start(make_server(Router(), port=0))
        for path in ("/v1/responses", "/v1/chat/completions"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path, {})[0], 404)

    def proxy(self, *, override=False, status=200, body=b'{"ok":true}', first_event=None,
              router=None):
        self.received = []
        self.streamed = []
        received, streamed = self.received, self.streamed

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append((self.path, self.headers.get("Authorization"), data))
                self.send_response(status)
                if first_event:
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(b"data: first\n\n")
                    self.wfile.flush()
                    # The client should receive the event before the upstream finishes.
                    streamed.append(first_event.wait(3))
                else:
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                self.wfile.write(body)

        port = self.start(ThreadingHTTPServer(("127.0.0.1", 0), Handler))
        self.port = self.start(make_server(router or Router(), port=0, override=override,
                                           upstream=f"http://127.0.0.1:{port}/v1"))

    def test_chat_forwards_body_and_authorization(self):
        self.proxy()
        path = "/v1/chat/completions"
        task = "把 hello 翻译成中文"
        data = {"model": "demo-model", "messages": [{"role": "user", "content": task}]}
        auth = "Bearer loopback-example"
        status, headers, body = self.request(path, data, headers={"Authorization": auth})
        self.assertEqual((status, body), (200, b'{"ok":true}'))
        effort = Router().decide(task).effort
        self.assertEqual(headers["X-EffortPilot-Effort"], effort)
        self.assertEqual(self.received, [(path, auth, {**data, "reasoning_effort": effort})])

    def test_new_api_price_change_adjusts_same_task_without_sending_it_to_pricing(self):
        prices = iter([0.25, 4])
        requests = []

        class Pricing(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                requests.append((self.path, self.headers.get("Authorization"),
                                 self.headers.get("Content-Length")))
                row = {"model_name": "demo-model", "quota_type": 0, "model_ratio": next(prices)}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"success": True, "data": [row]}).encode())

        port = self.start(ThreadingHTTPServer(("127.0.0.1", 0), Pricing))
        source = f"http://127.0.0.1:{port}/api/pricing"
        self.proxy(router=Router(pricing_source=source, cache_seconds=0))
        data = {"model": "demo-model", "input": "写一个 Python 函数处理 CSV"}
        for ratio in (0.25, 4):
            status, headers, _ = self.request("/v1/responses", data,
                                              headers={"Authorization": "Bearer loopback-example"})
            self.assertEqual(status, 200)
            self.assertEqual(float(headers["X-EffortPilot-Multiplier"]), ratio)
        self.assertEqual(requests, [("/api/pricing", None, None)] * 2)
        efforts = [row[2]["reasoning"]["effort"] for row in self.received]
        self.assertEqual(efforts, ["high", "low"])

    def test_responses_stream_preserves_summary_and_flushes_events(self):
        event = threading.Event()
        self.proxy(first_event=event, body=b"data: [DONE]\n\n")
        path = "/v1/responses"
        data = {"model": "demo-model", "input": "hello", "stream": True,
                "reasoning": {"effort": "auto", "summary": "auto"}}
        status, headers, body = self.request(path, data, first_event=event)
        self.assertEqual(status, 200)
        self.assertEqual(headers.get_content_type(), "text/event-stream")
        self.assertEqual(body, b"data: first\n\ndata: [DONE]\n\n")
        self.assertEqual(self.streamed, [True])
        effort = Router().decide("hello").effort
        self.assertEqual(headers["X-EffortPilot-Effort"], effort)
        expected = {**data, "reasoning": {"effort": effort, "summary": "auto"}}
        self.assertEqual(self.received, [(path, None, expected)])

    def test_explicit_effort_and_upstream_error_pass_through(self):
        error = b'{"error":"rate limited"}'
        self.proxy(status=429, body=error)
        path = "/v1/responses"
        data = {"model": "demo-model", "input": "hello", "reasoning": {"effort": "xhigh"}}
        status, _, body = self.request(path, data)
        self.assertEqual((status, body), (429, error))
        self.assertEqual(self.received, [(path, None, data)])

    def test_override_replaces_explicit_effort(self):
        self.proxy(override=True)
        path = "/v1/responses"
        data = {"model": "demo-model", "input": "hello", "reasoning": {"effort": "xhigh"}}
        status, headers, _ = self.request(path, data)
        self.assertEqual(status, 200)
        effort = Router().decide("hello").effort
        self.assertEqual(headers["X-EffortPilot-Effort"], effort)
        self.assertEqual(self.received[0][2]["reasoning"]["effort"], effort)
