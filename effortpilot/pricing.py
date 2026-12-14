"""Public New API price sheets and local JSON model multipliers."""

import json
import math
from contextlib import closing
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from pathlib import Path
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

from .ccswitch import load_prices

_MAX_BYTES = 8 * 1024 * 1024


def _read(source: str) -> bytes:
    if "://" not in source:
        path = Path(source).expanduser()
        if source.startswith(("//", "\\\\")) or not path.is_file():
            raise ValueError
        with path.open("rb") as stream:
            return stream.read(_MAX_BYTES + 1)

    url = urlsplit(source)
    if not url.hostname or url.username is not None or url.query or url.fragment:
        raise ValueError
    if url.scheme == "https":
        connection = HTTPSConnection
    elif url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1"):
        connection = HTTPConnection
    else:
        raise ValueError
    # A direct GET sends no model, prompt or authorization and never follows redirects.
    with closing(connection(url.hostname, url.port, timeout=4)) as client:
        client.request("GET", url.path or "/", headers={"Accept": "application/json"})
        with client.getresponse() as response:
            if response.status != 200:
                raise ValueError
            return response.read(_MAX_BYTES + 1)


def _ratio(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError
    if value < 0 or not math.isfinite(value):
        raise ValueError
    return float(value)


def _parse(payload: object) -> dict[str, float]:
    if not isinstance(payload, dict):
        raise ValueError
    rows = payload.get("data")
    if not isinstance(rows, list):
        # A flat mapping is convenient for offline use.
        return {key: _ratio(value) for key, value in payload.items()}
    if payload.get("success", True) is not True:
        raise ValueError
    ratios = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("model_name"), str):
            raise ValueError
        # Per-call and expression-based prices cannot be interpreted as a ratio.
        quota = row.get("quota_type", 0)
        if type(quota) is not int:
            raise ValueError
        if quota != 0 or row.get("billing_mode", "") not in ("", "ratio"):
            continue
        if row.get("billing_plugin_variants") and not row.get("ordinary_pricing"):
            continue
        if "model_ratio" in row:
            ratios.setdefault(row["model_name"], _ratio(row["model_ratio"]))
    return ratios


def _load(source: str) -> dict[str, float]:
    if source.startswith("ccswitch://"):
        baseline = source.removeprefix("ccswitch://") or "2"
        return load_prices(Path.home() / ".cc-switch", baseline)
    try:
        data = _read(source)
    except (OSError, HTTPException, ValueError, RuntimeError, OverflowError):
        raise ValueError("无法读取倍率表，请检查本地文件或公开 HTTPS 接口") from None
    if len(data) > _MAX_BYTES:
        raise ValueError("倍率表超过 8 MiB 限制")
    try:
        return _parse(json.loads(data.decode("utf-8-sig")))
    except (ValueError, RecursionError, OverflowError):
        raise ValueError("倍率表格式无效，请检查 JSON 结构和非负数值") from None


class PriceSheet:
    """Share one in-memory price sheet across threads. TTL is in seconds."""

    def __init__(self, source: str, ttl: int = 300):
        if not isinstance(source, str) or not source.strip():
            raise ValueError("请提供有效的倍率来源")
        if type(ttl) is not int or ttl < 0:
            raise ValueError("倍率缓存时间必须是非负整数秒")
        self.source = source
        self._ttl = ttl
        self._lock = Lock()
        self._updated: float | None = None
        self._prices: dict[str, float] = {}
        self._error: str | None = None

    def lookup(self, model: str) -> float | None:
        if not isinstance(model, str) or not model.strip():
            raise ValueError("请提供有效的模型名")
        if self._ttl == 0:
            return _load(self.source).get(model)
        # Hold the lock during refresh so concurrent callers share one download.
        with self._lock:
            lifetime = min(self._ttl, 15) if self._error else self._ttl
            if self._updated is None or monotonic() - self._updated >= lifetime:
                try:
                    self._prices = _load(self.source)
                    self._error = None
                except ValueError as exc:
                    self._prices = {}
                    self._error = str(exc)
                self._updated = monotonic()
            if self._error:
                raise ValueError(self._error)
            return self._prices.get(model)


def lookup_multiplier(source: str, model: str) -> float | None:
    """Read once and return the exact model's base ratio, or None if unavailable."""
    return PriceSheet(source, ttl=0).lookup(model)
