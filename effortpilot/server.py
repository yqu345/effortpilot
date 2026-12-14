"""Loopback preview and optional single-upstream streaming proxy."""

import hmac
import json
from contextlib import closing
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from urllib.parse import urlsplit

from .live import Live
from .meter import Observation, StreamMeter
from .router import Router

ROUTES = {"/v1/responses": "responses", "/v1/chat/completions": "chat",
          "/v1/responses/compact": "compact"}
MAX_BODY = 8 * 1024 * 1024
LOCAL = ("127.0.0.1", "localhost", "::1")


def _upstream(address):
    if address is None:
        return None
    url = urlsplit(address)
    if (not url.hostname or url.username is not None or url.query or url.fragment
            or not (url.scheme == "https" or url.scheme == "http" and url.hostname in LOCAL)):
        raise ValueError("上游需要 HTTPS 地址或本机 HTTP 地址，不能包含登录信息、查询或片段")
    _ = url.port  # Validate before starting the listener.
    return url


def _encode(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")


def _reject_constant(_):
    raise ValueError("非法 JSON 数值")


class Handler(BaseHTTPRequestHandler):
    # HTTP/1.0 closes responses cleanly when the upstream uses chunked transfer.
    timeout = 30
    server_version = "EffortPilot"
    sys_version = ""

    def log_message(self, *args):
        pass  # Do not record request paths, keys or prompts.

    def _reply(self, status, data, mime="application/json; charset=utf-8"):
        payload = data if isinstance(data, bytes) else _encode(data)
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; "
                         "script-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(payload)

    def _local(self):
        port = self.server.server_port
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        allowed = {f"localhost:{port}", f"127.0.0.1:{port}"}
        if port == 80:
            allowed.update(["localhost", "127.0.0.1"])
        if host not in allowed or origin not in (None, "http://" + host):
            self._reply(403, {"error": "仅允许本机同源请求"})
            return False
        return True

    def do_GET(self):
        if not self._local():
            return
        if self.path == "/":
            self._reply(200, self.server.page, "text/html; charset=utf-8")
        elif self.path == "/health":
            state = {"ok": True, "proxy": self.server.upstream is not None}
            if hasattr(self.server, "instance"):
                state["instance"] = self.server.instance
            self._reply(200, state)
        elif self.path == "/status":
            live = self.server.live
            if hasattr(self.server, "instance"):
                from .badge import diagnostics
                self._reply(200, dict(live.status(), instance=self.server.instance,
                                      badge=diagnostics()))
            else:
                self._reply(200, live.status(live.scope(self.headers)))
        elif self.path == "/v1/models" and self.server.upstream is not None:
            self._forward(None, None, catalog_scope=self.server.live.scope(self.headers))
        else:
            self._reply(404, {"error": "未知路径"})

    def do_POST(self):
        if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) != 1:
            return self._reply(411, {"error": "需要 Content-Length"})
        try:
            size = int(self.headers["Content-Length"])
            if not 0 <= size <= MAX_BODY:
                return self._reply(413, {"error": "请求上限为 8 MiB"})
            raw = self.rfile.read(size)
            if not self._local():
                return
            api = ROUTES.get(self.path)
            if self.path not in ("/preview", "/probe") and (api is None or self.server.upstream is None):
                return self._reply(404, {"error": "未知路径或代理未启用"})
            if self.headers.get_content_type() != "application/json" or self.headers.get(
                "Content-Encoding", "identity"
            ).lower() != "identity":
                return self._reply(415, {"error": "仅支持未压缩的 application/json"})
            data = json.loads(raw.decode("utf-8-sig"), parse_constant=_reject_constant)
            if not isinstance(data, dict) or len(raw) != size:
                raise ValueError
        except (ValueError, RecursionError):
            return self._reply(400, {"error": "需要完整的 UTF-8 JSON 对象"})
        try:
            live = self.server.live
            if self.path == "/probe":
                return self._probe(data)
            scope = live.scope(self.headers)
            if not api:
                model = data.get("model", "demo-model")
                report = live.report(scope, "responses", model)
                choice = self.server.router.decide(data.get("task"), model,
                                                   multiplier=data.get("multiplier"), levels=report["levels"])
                return self._reply(200, choice.to_dict())
            if api == "compact":
                return self._forward(raw, None)
            body, choice, ticket = live.route(data, api, self.server.override, scope)
            try:
                outgoing = raw if body == data else _encode(body)
            except (ValueError, RecursionError):
                live.finish(ticket, Observation(), 400)
                raise
        except (ValueError, RecursionError):
            return self._reply(400, {"error": "请检查任务文本、模型名和非负数字倍率"})
        self._forward(outgoing, choice, ticket)

    def _probe(self, data):
        """One fixed input to the installed loopback relay. Never forward client headers."""
        key = getattr(self.server, "probe_key", None)
        supplied = self.headers.get("X-EffortPilot-Probe", "")
        live, url = self.server.live, self.server.upstream
        if (not key or not supplied.isascii() or not hmac.compare_digest(key, supplied)
                or not url or url.scheme != "http" or url.hostname != "127.0.0.1"
                or not url.port or url.path.rstrip("/") != "/v1" or not live.cc):
            return self._reply(403, {"error": "未启用本机校准或凭据无效"})
        model, effort = data.get("model"), data.get("effort")
        scope = live.scope()
        if (not model or model != live.model or data.get("confirm_cost") is not True
                or set(data) != {"model", "effort", "confirm_cost"}
                or effort not in live.report(scope, "responses", model)["candidates"]):
            return self._reply(400, {"error": "请确认校准范围和费用"})
        prompt = [{"role": "user", "content": [{"type": "input_text", "text": "Reply only OK."}]}]
        payload = _encode(dict(model=model, input=prompt, reasoning={"effort": effort},
                               max_output_tokens=96, stream=True, store=False))
        ticket = live.begin(scope, "responses", model, effort)
        try:
            with closing(HTTPConnection(url.hostname, url.port, timeout=60)) as conn:
                conn.request("POST", "/v1/responses", payload, {"Content-Type": "application/json",
                                                               "Accept": "text/event-stream"})
                with conn.getresponse() as upstream:
                    meter = StreamMeter(upstream.getheader("Content-Type") or "")
                    while chunk := upstream.read1(65536):
                        meter.feed(chunk)
                    status, observed = upstream.status, meter.finish()
        except (OSError, HTTPException, ValueError):
            live.finish(ticket, Observation(), 502)
            return self._reply(502, {"error": "校准请求中断，未重试"})
        summary = live.finish(ticket, observed, status)
        fields = ("requested", "reported", "status", "completed", "rejected_effort",
                  "input_tokens", "output_tokens", "usd", "cost_source")
        result = {k: summary[k] for k in fields}
        if observed.unsupported_parameter:
            result["unsupported_parameter"] = True
        if observed.model and observed.model != model:
            result["model_changed"] = True
        self._reply(200, result)

    def _forward(self, payload, choice, ticket=None, catalog_scope=None):
        url = self.server.upstream
        connection = HTTPSConnection if url.scheme == "https" else HTTPConnection
        path = url.path.rstrip("/") + self.path.removeprefix("/v1")
        headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
        for key in ("Authorization", "Accept", "OpenAI-Organization", "OpenAI-Project",
                    "OpenAI-Beta", "Idempotency-Key", "X-Client-Request-Id", "User-Agent",
                    "Originator", "Session-Id", "Thread-Id", "X-Codex-Beta-Features",
                    "X-Codex-Exclude", "X-Codex-Exclude-Stream-Fields", "X-Codex-Turn-Metadata",
                    "X-Codex-Window-Id", "X-OpenAI-Internal-Codex-Responses-Lite",
                    "X-Codex-Turn-State", "ChatGPT-Account-Id"):
            if key in self.headers:
                headers[key] = self.headers[key]
        started = False
        meter = None
        status = 502
        catalog = bytearray() if catalog_scope else None
        try:
            with closing(connection(url.hostname, url.port, timeout=180)) as conn:
                conn.request(self.command, path, body=payload, headers=headers)
                with conn.getresponse() as response:
                    status = response.status
                    if ticket:
                        meter = StreamMeter(response.getheader("Content-Type") or "")
                    self.send_response(response.status)
                    for key in ("Content-Type", "Content-Encoding", "X-Request-Id", "Retry-After",
                                "X-Codex-Turn-State", "OpenAI-Processing-Ms"):
                        if response.getheader(key):
                            self.send_header(key, response.getheader(key))
                    if response.length is not None:
                        self.send_header("Content-Length", str(response.length))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
                    if choice:
                        if choice.effort:
                            self.send_header("X-EffortPilot-Effort", choice.effort)
                        self.send_header("X-EffortPilot-Score", str(choice.score))
                        self.send_header("X-EffortPilot-Multiplier", str(choice.multiplier))
                        if choice.warnings:
                            self.send_header("X-EffortPilot-Warning", "check-model-or-pricing")
                    started = True
                    self.end_headers()
                    while chunk := response.read1(64 * 1024):
                        self.wfile.write(chunk)
                        self.wfile.flush()
                        if meter:
                            meter.feed(chunk)
                        if catalog is not None:
                            if len(catalog) + len(chunk) <= MAX_BODY:
                                catalog.extend(chunk)
                            else:
                                catalog = None
                    if catalog and status == 200:
                        self.server.live.discover(catalog_scope, catalog)
        except (OSError, HTTPException, ValueError):
            status = 502
            # A second response after a partial stream would corrupt the event data.
            if not started:
                self._reply(502, {"error": "连接上游失败"})
        finally:
            if ticket:
                self.server.live.finish(ticket, meter.finish() if meter else Observation(), status)


def make_server(router: Router, *, port: int = 8765, upstream: str | None = None,
                override: bool = False, live: Live | None = None) -> ThreadingHTTPServer:
    if not 0 <= port <= 65535:
        raise ValueError("端口应为 0 到 65535")
    target = _upstream(upstream)
    page = files("effortpilot").joinpath("playground.html").read_bytes()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    if (target and target.scheme == "http" and target.hostname in LOCAL
            and (target.port or 80) == server.server_port):
        server.server_close()
        raise ValueError("上游不能指向本服务")
    server.router = router
    server.live = live or Live(router, upstream or "")
    server.upstream = target
    server.override = override
    server.page = page
    return server
