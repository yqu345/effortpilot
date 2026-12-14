"""Loopback preview and optional single-upstream streaming proxy."""

import json
from contextlib import closing
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from urllib.parse import urlsplit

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
        elif self.path == "/v1/models" and self.server.upstream is not None:
            self._forward(None, None)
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
            if self.path != "/preview" and (api is None or self.server.upstream is None):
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
            if not api:
                choice = self.server.router.decide(data.get("task"), data.get("model", "demo-model"),
                                                   multiplier=data.get("multiplier"))
                return self._reply(200, choice.to_dict())
            if api == "compact":
                return self._forward(raw, None)
            body, choice = self.server.router.route(data, api, override=self.server.override)
            outgoing = raw if body == data else _encode(body)
        except (ValueError, RecursionError):
            return self._reply(400, {"error": "请检查任务文本、模型名和非负数字倍率"})
        self._forward(outgoing, choice)

    def _forward(self, payload, choice):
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
        try:
            with closing(connection(url.hostname, url.port, timeout=180)) as conn:
                conn.request(self.command, path, body=payload, headers=headers)
                with conn.getresponse() as response:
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
        except (OSError, HTTPException, ValueError):
            # A second response after a partial stream would corrupt the event data.
            if not started:
                self._reply(502, {"error": "连接上游失败"})


def make_server(router: Router, *, port: int = 8765, upstream: str | None = None,
                override: bool = False) -> ThreadingHTTPServer:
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
    server.upstream = target
    server.override = override
    server.page = page
    return server
