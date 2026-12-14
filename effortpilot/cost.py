"""Read a per-response CC Switch cost or estimate it from local Codex prices."""

import math
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal, DecimalException, localcontext
from pathlib import Path

from .ccswitch import _blank, _select


@dataclass(frozen=True)
class Cost:
    usd: str | None
    source: str


_UNKNOWN = Cost(None, "unknown")
_PRICES = ("input_cost_per_million", "output_cost_per_million",
           "cache_read_cost_per_million", "cache_creation_cost_per_million")

# CC Switch src-tauri/src/proxy/usage/codex_pricing.rs. Do not extrapolate
# these price adjustments to unknown models or apply them to logged amounts.
_TIERED = {
    "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.3-astra", "gpt-6.3-dawn",
    "gpt-6.3-sol", "gpt-6.3-mini", "gpt-6.3-ultra", "gpt-6.3-cross",
}


def _amount(value) -> Decimal:
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < 0 or abs(amount.adjusted()) > 50:
        raise ValueError
    return amount


def _logged(db, model, counts, started, finished):
    total, output, reads, writes = counts
    if not (math.isfinite(started) and math.isfinite(finished) and 0 < started <= finished):
        return None
    # created_at is the completion time in integer Unix seconds. Require both
    # endpoints to agree within three seconds, including timestamp truncation.
    # CC Switch semantics: 0 legacy (reads included), 1 total, 2 fresh only.
    try:
        matches = db.execute("""
            SELECT total_cost_usd FROM proxy_request_logs
            WHERE app_type = 'codex' AND data_source = 'proxy'
              AND status_code BETWEEN 200 AND 299
              AND created_at BETWEEN ? AND ?
              AND latency_ms >= 0 AND abs(created_at - latency_ms / 1000.0 - ?) <= 3
              AND coalesce(nullif(request_model, ''), model) = ? COLLATE BINARY
              AND output_tokens = ? AND cache_read_tokens = ? AND cache_creation_tokens = ?
              AND CASE input_token_semantics
                    WHEN 0 THEN input_tokens + cache_creation_tokens
                    WHEN 1 THEN input_tokens
                    WHEN 2 THEN input_tokens + cache_read_tokens + cache_creation_tokens
                  END = ?
            LIMIT 2
        """, (finished - 3, finished + 3, started, model, output, reads, writes, total)).fetchall()
        if len(matches) == 1:
            return _amount(matches[0][0])
    except (sqlite3.OperationalError, DecimalException, ValueError):
        # Older schemas or unusable logs can still have a valid price table.
        pass
    return None


def _multiplier(db):
    active = next(_select(db, "SELECT cost_multiplier FROM providers "
                          "WHERE app_type='codex' AND is_current=1"), (None,))[0]
    if _blank(active):
        active = next(_select(db, "SELECT default_cost_multiplier FROM proxy_config "
                              "WHERE app_type='codex'"), (None,))[0]
    return Decimal(1) if _blank(active) else _amount(active)


def _estimate(db, model, counts, service_tier):
    total, output, reads, writes = counts
    # OpenAI input_tokens already includes cache reads and writes. Reasoning
    # tokens likewise count towards output_tokens and must not be added again.
    units = (total - reads - writes, output, reads, writes)
    fields = ", ".join(name if count else "0" for name, count in zip(_PRICES, units))
    row = db.execute(f"SELECT {fields} FROM model_pricing WHERE model_id = ? COLLATE BINARY",
                     (model,)).fetchone()
    if row is None:
        return None
    fresh, generated, cached, created = (n * _amount(rate) for n, rate in zip(units, row))
    multiplier = _multiplier(db)
    if model in _TIERED:
        if total > 272_000:
            fresh *= 2
            generated *= Decimal("1.5")
            cached *= 2
        if service_tier in ("fast", "priority"):
            multiplier *= 2
    return (fresh + generated + cached + created) * multiplier / 1_000_000


def quote(directory: Path, model: str, input_tokens: int | None, output_tokens: int | None,
          cached_tokens: int | None, started: float, *, finished: float | None = None,
          cache_write_tokens: int | None = None, service_tier: str | None = None) -> Cost:
    """Quote one Codex response, using Unix seconds and cache-inclusive input.

    A logged CC Switch cost is itself a local calculation, not a provider bill.
    Without a cache breakdown, only estimate and assume zero cache reads.
    """
    if not isinstance(model, str) or not model.strip():
        return _UNKNOWN
    reads = 0 if cached_tokens is None else cached_tokens
    writes = 0 if cache_write_tokens is None else cache_write_tokens
    counts = (input_tokens, output_tokens, reads, writes)
    if any(type(n) is not int or not 0 <= n < 2**63 for n in counts):
        return _UNKNOWN
    if reads + writes > input_tokens or not (input_tokens or output_tokens):
        return _UNKNOWN
    try:
        path = directory / "cc-switch.db"
        if not path.is_file():
            return _UNKNOWN
        end = time.time() if finished is None else finished
        uri = path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db, localcontext() as ctx:
            ctx.prec = 50
            logged = None if cached_tokens is None else _logged(db, model, counts, started, end)
            if logged:
                return Cost(format(logged.normalize(), "f"), "ccswitch")
            # CC Switch also writes zero when pricing is missing. Only treat
            # zero as free if the local model prices corroborate it.
            estimate = _estimate(db, model, counts, service_tier)
            if estimate is not None:
                if logged == estimate == 0:
                    return Cost("0", "ccswitch")
                return Cost(format(estimate.normalize(), "f"), "estimate")
    except (OSError, sqlite3.Error, DecimalException, TypeError, ValueError, OverflowError):
        pass
    return _UNKNOWN
