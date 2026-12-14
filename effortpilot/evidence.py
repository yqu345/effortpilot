"""Per-gateway effort evidence. Never store prompts, replies, account IDs or keys."""

import hashlib
import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

from .meter import Observation
from .router import THRESHOLDS


def channel(upstream: str, cc: Path | None = None) -> str:
    """CC Switch can change providers while retaining its localhost URL."""
    provider = ""
    if cc is not None:
        try:
            uri = (cc / "cc-switch.db").resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=0.15)) as db:
                row = db.execute("SELECT id FROM providers WHERE app_type='codex' "
                                 "AND is_current=1").fetchone()
                if row:
                    provider = str(row[0])
        except (OSError, sqlite3.Error):
            pass
    return hashlib.sha256((upstream.rstrip("/") + "|" + provider).encode()).hexdigest()[:24]


def _ordered(seq):
    return [k for k in THRESHOLDS if k in seq]


class Evidence:
    """A successful HTTP response alone proves neither the level nor the model."""

    def __init__(self, path: Path | None = None, ttl: int = 7 * 86400):
        self.path = path
        self.ttl = ttl
        self.lock = threading.RLock()
        self.rows = {}
        if path:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self.rows = data
            except (ValueError, OSError, RecursionError):
                pass

    def _row(self, key):
        """Return validated, unexpired observations indexed by requested level."""
        items = self.rows.get(key)
        if not isinstance(items, dict):
            return {}
        keep = {}
        now = time.time()
        for level, row in items.items():
            if level not in THRESHOLDS or not isinstance(row, dict):
                continue
            ts = row.get("at")
            if type(ts) not in (int, float) or not now - self.ttl < ts <= now:
                continue
            result = row.get("result")
            if result not in (*THRESHOLDS, "rejected", "accepted", "unsupported"):
                continue
            keep[level] = row
        return keep

    @staticmethod
    def key(scope, api, model):
        return hashlib.sha256(json.dumps([scope, api, model]).encode()).hexdigest()

    def record(self, key: str, requested: str | None, obs: Observation, status: int,
               *, at: float | None = None):
        if not isinstance(requested, str) or requested not in THRESHOLDS:
            return
        allowed = []
        if obs.rejected_effort and status in (200, 400, 422):
            result = "unsupported" if obs.unsupported_parameter else "rejected"
            allowed = _ordered(obs.allowed_levels)
        elif obs.completed and 200 <= status < 300:
            result = obs.effort if obs.effort in THRESHOLDS else "accepted"
        else:
            return
        current = time.time()
        now = current if at is None else at
        if type(now) not in (int, float) or not current - self.ttl < now <= current:
            return
        with self.lock:
            values = self._row(key)
            old = values.get(requested, {})
            if old.get("at", 0) > now:
                return
            # Do not let a response with no effort field erase stronger evidence.
            if result == "accepted" and old and old["result"] != result:
                return
            if (old.get("result") == result and old.get("allowed") == allowed
                    and now - old["at"] < 300
                    and not any((allowed or v.get("allowed") or result == "unsupported"
                                 or v["result"] == "unsupported") and v["at"] > old["at"]
                                for v in values.values())):
                return
            values[requested] = {"at": now, "result": result, "allowed": allowed}
            self.rows[key] = values
            if self.path:
                try:
                    if len(self.rows) > 256:
                        self.rows = {k: v for k in list(self.rows) if (v := self._row(k))}
                        while len(self.rows) > 256:
                            del self.rows[next(iter(self.rows))]
                    temp = self.path.with_suffix(".tmp")
                    temp.write_text(json.dumps(self.rows, allow_nan=False), encoding="utf-8")
                    os.replace(temp, self.path)
                except (OSError, ValueError):
                    pass  # Read-only installations still learn in memory.

    def report(self, key: str, candidates) -> dict:
        candidates = _ordered(tuple(candidates))
        with self.lock:
            rows = self._row(key)
        allowed = set(candidates)
        disabled_at = max((row["at"] for row in rows.values() if row["result"] == "unsupported"),
                          default=None)
        disabled = disabled_at is not None and not any(
            row["at"] > disabled_at and row["result"] == key for key, row in rows.items()
        )
        explicit = [v for v in rows.values() if v["result"] == "rejected" and
                    isinstance(v.get("allowed"), list) and _ordered(v["allowed"])]
        if explicit:
            latest = max(explicit, key=lambda row: row["at"])
            allowed.intersection_update(_ordered(latest["allowed"]))
            # A later directly confirmed request outranks an older enumeration.
            allowed.update(k for k, r in rows.items() if k in candidates and
                           r["at"] > latest["at"] and r["result"] == k)
        remapped, verified, rejected, unconfirmed = {}, [], [], []
        for level in candidates:
            result = rows.get(level, {}).get("result")
            if disabled or result in ("unsupported", "rejected"):
                rejected.append(level)
                allowed.discard(level)
            elif result == "accepted":
                unconfirmed.append(level)
            elif result == level and level in allowed:
                verified.append(level)
            elif result in THRESHOLDS and result != level:
                remapped[level] = result
                allowed.discard(level)
        return dict(candidates=_ordered(candidates), levels=_ordered(allowed),
                    verified_levels=_ordered(verified), rejected=_ordered(rejected),
                    remapped=remapped, unconfirmed=_ordered(unconfirmed),
                    verified=len(verified), candidate_count=len(candidates),
                    **({"unsupported_parameter": True} if disabled else {}))
