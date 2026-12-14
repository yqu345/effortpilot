"""Bounded, in-memory extraction of response metadata. Never retain output text."""

import json
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Observation:
    model: str | None = None
    effort: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None
    rejected_effort: bool = False
    completed: bool = False
    allowed_levels: tuple[str, ...] = ()
    service_tier: str | None = None
    cache_write_tokens: int | None = None
    unsupported_parameter: bool = False


_LIMIT = 4 * 1024 * 1024  # Per JSON body or SSE event, not the entire stream.
_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
_EVENTS = ("response.created", "response.queued", "response.in_progress", "response.completed",
           "response.incomplete", "response.failed", "response.cancelled")
_INVALID = ("invalid_value", "unsupported_value", "unsupported_parameter", "invalid_parameter",
            "invalid_enum_value", "unsupported_reasoning_effort", "invalid_reasoning_effort")


def _allowed(error: dict) -> tuple[str, ...]:
    for source in (error, error.get("details")):
        if isinstance(source, dict):
            for key in ("allowed_values", "supported_values", "allowed_levels", "supported_levels",
                        "allowed_efforts", "supported_efforts", "enum"):
                values = source.get(key)
                if isinstance(values, list):
                    return tuple(dict.fromkeys(v for v in values if v in _LEVELS))
    # Some providers include the explicit enumeration only in the error message.
    message = error.get("message")
    if not isinstance(message, str):
        return ()
    match = re.search(r"\b(?:(?:supported|allowed|valid) (?:values|levels)(?: are)?|must be one of)"
                      r"(?:\s*:)?\s*([^.;\n]{1,256})(?:[.;\n]|$)", message[:4096], re.I)
    if not match:
        return ()
    values = re.findall(r"\w+", match[1].lower())
    if any(v not in (*_LEVELS, "and", "or") for v in values):
        return ()
    return tuple(dict.fromkeys(v for v in values if v in _LEVELS))


def _rejected(error: dict) -> bool:
    if error.get("type") not in (None, "error", "invalid_request_error", "validation_error"):
        return False
    if error.get("code") not in _INVALID:
        return False
    param = error.get("param")
    if param is None:
        return error["code"] in ("invalid_reasoning_effort", "unsupported_reasoning_effort")
    return isinstance(param, str) and bool(re.fullmatch(
        r"(?:input(?:\[\d+\]|\.\d+)\.)?reasoning\.effort|reasoning_effort", param
    ))


class StreamMeter:
    """Feed arbitrary byte chunks. finish() releases buffers and returns metadata only."""

    def __init__(self, content_type: str):
        mime = content_type.partition(";")[0].strip().lower()
        self._stream = mime == "text/event-stream"
        self._skip = not (self._stream or mime == "application/json" or mime.endswith("+json"))
        self._buffer = bytearray()
        self._cr = False
        self._chat = False
        self._failed = False
        self._closed = False
        self._fields = {}

    def feed(self, data: bytes) -> None:
        if self._closed or not data:
            return
        if not self._stream:
            if len(self._buffer) + len(data) > _LIMIT:
                self._skip = True
                self._buffer.clear()
            elif not self._skip:
                self._buffer.extend(data)
            return
        for start in range(0, len(data), 65536):
            chunk = data[start:start + 65536]
            if self._cr and chunk.startswith(b"\n"):
                chunk = chunk[1:]
            self._cr = chunk.endswith(b"\r")
            # Normalize even a CRLF pair split across two feed() calls.
            offset = max(0, len(self._buffer) - 1)
            self._buffer.extend(chunk.replace(b"\r\n", b"\n").replace(b"\r", b"\n"))
            first = 0
            while (end := self._buffer.find(b"\n\n", offset)) >= 0:
                if not self._skip and end - first <= _LIMIT:
                    self._event(bytes(self._buffer[first:end]))
                self._skip = False
                offset = first = end + 2
            if first:
                del self._buffer[:first]
            if len(self._buffer) > _LIMIT + 1:
                self._skip = True
                del self._buffer[:-1]  # Keep a possible start of the event delimiter.

    def finish(self) -> Observation:
        if not self._closed and not self._skip and 0 < len(self._buffer) <= _LIMIT:
            if self._stream:
                self._event(bytes(self._buffer))
            else:
                self._read(self._buffer)
        self._closed = True
        self._buffer.clear()
        return Observation(**self._fields)

    def _event(self, event: bytes) -> None:
        lines = event.removeprefix(b"\xef\xbb\xbf").split(b"\n")
        kind = next((s[6:].strip().decode("ascii", "replace") for s in lines if s.startswith(b"event:")), "")
        data = b"\n".join(s[5:].lstrip(b" ") for s in lines if s.startswith(b"data:"))
        if data.strip() == b"[DONE]":
            if self._chat and not self._failed:
                self._fields["completed"] = True
        elif data:
            self._read(data, kind)

    def _read(self, data: bytes | bytearray, event: str = "") -> None:
        try:
            obj = json.loads(data)
        except (ValueError, RecursionError):
            return
        if not isinstance(obj, dict) or self._failed:
            return
        kind = obj.get("type", event)
        if kind in _EVENTS:
            obj = obj.get("response", obj)
            if not isinstance(obj, dict):
                return
        elif kind not in ("", "message", "error"):
            return  # In particular, never inspect output deltas.
        error = obj.get("error", obj if kind == "error" else None)
        if error is not None or kind == "error":
            if isinstance(error, dict) and _rejected(error):
                self._fields.update(rejected_effort=True, allowed_levels=_allowed(error))
                if (error.get("code") == "unsupported_parameter"
                        and error.get("param") in ("reasoning.effort", "reasoning_effort")):
                    self._fields["unsupported_parameter"] = True
            self._failed = True
        if kind in ("response.failed", "response.incomplete", "response.cancelled") or (
            obj.get("status") in ("failed", "incomplete", "cancelled")
        ):
            self._failed = True
        if self._failed:
            self._fields["completed"] = False
        elif kind == "response.completed" or obj.get("status") == "completed":
            self._fields["completed"] = True

        choices = obj.get("choices")
        if isinstance(choices, list) or obj.get("object") in ("chat.completion", "chat.completion.chunk"):
            self._chat = True
            finished = isinstance(choices, list) and any(
                isinstance(c, dict) and isinstance(c.get("finish_reason"), str) and c["finish_reason"]
                for c in choices
            )
            if not self._failed and (finished or obj.get("object") == "chat.completion"):
                self._fields["completed"] = True

        model = obj.get("model")
        if isinstance(model, str) and re.fullmatch(r"[\w.+:/@#~\[\]-]{1,512}", model):
            self._fields["model"] = model
        tier = obj.get("service_tier")
        if isinstance(tier, str) and re.fullmatch(r"[\w.-]{1,48}", tier):
            self._fields["service_tier"] = tier
        reasoning = obj.get("reasoning")
        effort = reasoning.get("effort") if isinstance(reasoning, dict) else obj.get("reasoning_effort")
        if effort in _LEVELS:
            self._fields["effort"] = effort
        usage = obj.get("usage")
        if isinstance(usage, dict):
            self._tokens("input_tokens", usage.get("input_tokens", usage.get("prompt_tokens")))
            self._tokens("output_tokens", usage.get("output_tokens", usage.get("completion_tokens")))
            details = usage.get("input_tokens_details", usage.get("prompt_tokens_details"))
            if isinstance(details, dict):
                self._tokens("cached_tokens", details.get("cached_tokens"))
                self._tokens("cache_write_tokens", details.get("cache_write_tokens"))

    def _tokens(self, name: str, value) -> None:
        if type(value) is int and 0 <= value < 2 ** 63:
            self._fields[name] = value
