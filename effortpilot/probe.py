"""Bounded, explicitly opted-in calibration through the installed local daemon."""

import json
import re
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from pathlib import Path

from . import codex
from .router import THRESHOLDS


def _scope(root):
    try:
        state = codex._read_state(root)
        port = state["port"]
        local = f"http://127.0.0.1:{port}/v1"
        original = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/v1/?", state["upstream"])
        if (type(port) is not int or not 1024 <= port <= 65535 or state["local"] != local
                or not original or not 1024 <= int(original[1]) <= 65535 or int(original[1]) == port
                or not isinstance(state["instance"], str) or not state["instance"]):
            raise ValueError
        current = Path(state["config"]).read_bytes()
        backup = Path(state["backup"]).read_bytes()
        model = codex._parse(current).get("model")
        if (codex.provider(current) != (state["provider"], local)
                or codex.provider(backup) != (state["provider"], state["upstream"])
                or not isinstance(model, str) or not re.fullmatch(r"[\w.+:/@#~\[\]-]{1,512}", model)):
            raise ValueError
    except (ValueError, OSError, TypeError, KeyError, RecursionError):
        raise ValueError("校准需要原始本机 CC Switch Responses 配置和已接入的活动模型") from None

    if not codex._healthy(state):
        raise ValueError("无法确认本机服务，请检查 Codex 集成状态")
    live = codex._local_json(state, "/status")
    if (not live or live.get("instance", state["instance"]) != state["instance"]
            or live.get("model") != model):
        raise ValueError("服务与当前模型不一致，请检查本机服务状态")
    levels = live.get("candidates")
    if not isinstance(levels, list) or any(not isinstance(v, str) or v not in THRESHOLDS for v in levels):
        raise ValueError("服务未提供有效的候选档位，请检查版本")
    return port, model, list(dict.fromkeys(levels))[:6]


def _once(port, key, model, effort):
    body = json.dumps(dict(model=model, effort=effort, confirm_cost=True)).encode()
    headers = {"Content-Type": "application/json", "X-EffortPilot-Probe": key}
    failure = dict(requested=effort, completed=False, stopped=True)
    try:
        # A fresh connection for each request, with no retry or redirect handler.
        with closing(HTTPConnection("127.0.0.1", port, timeout=190)) as client:
            client.request("POST", "/probe", body=body, headers=headers)
            with client.getresponse() as response:
                if response.status != 200:
                    return dict(failure, local_status=response.status)
                raw = response.read(8193)
        if len(raw) > 8192:
            raise ValueError
        data = json.loads(raw)
        status = data["status"]
        reported = data.get("reported")
        if (data["requested"] != effort or (reported is not None and reported not in THRESHOLDS)
                or type(status) is not int or not 100 <= status <= 599
                or type(data["completed"]) is not bool):
            raise ValueError
        # Only return known metadata, never raw upstream text, headers or errors.
        result = dict(requested=effort, reported=reported, status=status, completed=data["completed"],
                      rejected_effort=data.get("rejected_effort") is True)
        for field in ("input_tokens", "output_tokens"):
            count = data.get(field)
            result[field] = count if type(count) is int and count >= 0 else None
        usd, source = data.get("usd"), data.get("cost_source")
        result["usd"] = usd if isinstance(usd, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", usd) else None
        result["cost_source"] = source if source in ("ccswitch", "estimate") else "unknown"
        for flag in ("unsupported_parameter", "model_changed"):
            if data.get(flag) is True:
                result[flag] = True
                result["stopped"] = True
        # A stream may reject the effort after the HTTP 200 headers were sent.
        if not (200 <= status < 300 and result["completed"]
                or status in (200, 400, 422) and result["rejected_effort"]):
            result["stopped"] = True
        return result
    except (OSError, HTTPException, ValueError, TypeError, KeyError, RecursionError):
        return dict(failure, error="请求中断或响应无效，已停止校准")


def probe(root: Path, confirm_cost: bool) -> list[dict]:
    """Preview the scope for free. Only explicit confirmation enables paid requests."""
    port, model, candidates = _scope(root)
    if confirm_cost is not True:
        return [dict(model=model, candidates=candidates, max_requests=len(candidates), confirmed=False)]
    if not candidates:
        return []
    try:
        key = (root / "probe.key").read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", key):
            raise ValueError
    except (OSError, ValueError):
        raise ValueError("当前校准凭据不可用，请检查本机服务状态") from None
    results = []
    for level in candidates:
        result = _once(port, key, model, level)
        results.append(result)
        if result.get("stopped"):
            break
    return results
