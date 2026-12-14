"""Read only CC Switch model prices and the Codex cost multiplier."""

import json
import math
import sqlite3
from contextlib import closing
from pathlib import Path


def _blank(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _number(value) -> float:
    # CC Switch can store decimal costs as strings.
    if type(value) not in (int, float, str):
        raise ValueError
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError
    return number


def _prices(rows) -> dict[str, float]:
    result = {}
    for model, cost in rows:
        if not isinstance(model, str) or not model.strip():
            raise ValueError
        if not _blank(cost):
            result[model] = _number(cost)
    return result


def _select(db, statement):
    try:
        return db.execute(statement)
    except sqlite3.OperationalError as exc:
        # Older installations may lack one of these optional tables or fields.
        if str(exc).startswith(("no such table:", "no such column:")):
            return iter(())
        raise


def _database(path: Path) -> tuple[dict[str, float], float]:
    if not path.is_file():
        return {}, 1.0
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
        prices = _prices(_select(db, "SELECT model_id, input_cost_per_million FROM model_pricing"))
        active = next(_select(db, "SELECT cost_multiplier FROM providers "
                              "WHERE app_type='codex' AND is_current=1"), (None,))[0]
        if _blank(active):
            active = next(_select(db, "SELECT default_cost_multiplier FROM proxy_config "
                                  "WHERE app_type='codex'"), (None,))[0]
        return prices, 1.0 if _blank(active) else _number(active)


def load_prices(directory: Path, baseline: float = 2.0) -> dict[str, float]:
    """Normalize USD per million input tokens, then apply the Codex multiplier.

    The reference is $2 per million input tokens = 1× by default. Supply a
    different positive baseline to change it. This is not a billing estimate.
    """
    try:
        reference = _number(baseline)
        if not reference:
            raise ValueError
        prices, multiplier = _database(directory / "cc-switch.db")
        if not prices:
            path = directory / "model-pricing.json"
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
                raise ValueError
            rows = payload["models"]
            if not all(isinstance(row, dict) for row in rows):
                raise ValueError
            prices = _prices((row.get("modelId"), row.get("inputCostPerMillion")) for row in rows)
        if not prices:
            raise ValueError
        return {name: _number(cost / reference * multiplier) for name, cost in prices.items()}
    except (OSError, sqlite3.Error, ValueError, OverflowError, RecursionError):
        raise ValueError("CC Switch 倍率不可用，请检查价格表、提供商倍率和正数基准价") from None
