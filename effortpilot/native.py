"""Synchronize a private Codex catalog copy without editing the source catalog."""

import hashlib
import json
import re
import threading
from pathlib import Path

from .catalog import build_catalog, swap_settings
from .router import THRESHOLDS

_LOCK = threading.Lock()
CATALOG = "catalog-auto.json"
RECORD = "catalog-state.json"


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _metadata(data):
    obj = json.loads(data)
    if (not isinstance(obj, dict) or not isinstance(obj.get("model"), str)
            or not isinstance(obj.get("original_path"), str) or not obj["original_path"].strip()
            or not isinstance(obj.get("digest"), str)
            or any(obj[k] is not None and obj[k] not in THRESHOLDS
                   for k in ("original_effort", "applied_effort"))):
        raise ValueError("自动模型目录的恢复记录无效")
    return obj


def _generate(source, model, report, original):
    levels = report["levels"]
    verified = report.get("verified_levels", [])
    rejected = report.get("rejected", [])
    remapped = report.get("remapped", {})
    if not isinstance(remapped, dict) or any(
        not isinstance(group, (tuple, list)) for group in (levels, verified, rejected)
    ):
        raise ValueError
    allowed = tuple(k for k in THRESHOLDS if k in levels and k not in remapped and k not in rejected)
    if not allowed:
        raise ValueError
    generated = build_catalog(source, model, allowed, tuple(verified))
    catalog = json.loads(generated)
    row = next(row for row in catalog["models"] if row.get("slug") == model)
    available = {item["effort"] for item in row["supported_reasoning_levels"]}
    best = max(available.intersection(verified), key=THRESHOLDS.__getitem__, default=None)
    # A directly confirmed level outranks the result of a remapped request.
    effort = original
    if original is not None and original not in available:
        reported = remapped.get(original)
        effort = best or (reported if reported in available else row["default_reasoning_level"])
    old_default = next(item.get("default_reasoning_level") for item in json.loads(source)["models"]
                       if item.get("slug") == model)
    if best and old_default not in available and row["default_reasoning_level"] != best:
        row["default_reasoning_level"] = best
        generated = (json.dumps(catalog, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
    return generated, effort


def _commit(changes):
    from .codex import _save

    # Publish the catalog and recovery record before the TOML points at either.
    done = []
    try:
        for path, before, after in changes:
            if before == after:
                continue
            if before is None and path.exists():
                raise ValueError("目录文件已被其他程序创建")
            _save(path, after, before)
            done.append((path, before, after))
    except (OSError, ValueError):
        for path, before, after in reversed(done):
            if path.is_file() and path.read_bytes() == after:
                if before is None:
                    path.unlink()
                else:
                    _save(path, before, after)
        raise


def _sync(root, state, model, report):
    from .codex import _parse, _read_state, provider

    config = Path(state["config"])
    raw = config.read_bytes()
    settings = _parse(raw)
    name, address = provider(raw)
    if (address != state["local"] or name != state.get("provider", name)
            or settings.get("model") != model):
        return False
    target = root.resolve() / CATALOG
    record = root / RECORD
    if target.is_symlink() or record.is_symlink() or config.is_symlink():
        return False
    current_path = settings.get("model_catalog_json")
    current_effort = settings.get("model_reasoning_effort")
    if not isinstance(current_path, str) or (current_effort is not None and current_effort not in THRESHOLDS):
        return False
    prior = record.read_bytes() if record.is_file() else None
    existing = target.read_bytes() if target.is_file() else None
    if prior is None:
        if existing is not None or current_path == str(target):
            return False
        # Do not take ownership of settings edited between install and first sync.
        if state.get("backup"):
            initial = _parse(Path(state["backup"]).read_bytes())
            if any(initial.get(k) != settings.get(k) for k in
                   ("model", "model_catalog_json", "model_reasoning_effort")):
                return False
        saved = dict(model=model, original_path=current_path, original_effort=current_effort)
    else:
        saved = _metadata(prior)
        if (current_path != str(target) or model != saved["model"]
                or current_effort != saved["applied_effort"]
                or (existing is not None and saved["digest"] != _digest(existing))):
            return False
    path = saved["original_path"]
    if not path.strip() or "://" in path or path.startswith(("//", "\\\\")):
        return False
    source = config.parent / Path(path).expanduser()
    if source.resolve() in (target, record.resolve(), config.resolve()):
        return False
    generated, effort = _generate(source.read_bytes(), model, report, saved["original_effort"])
    updated = swap_settings(raw, current_path, str(target), current_effort, effort)
    saved.update(applied_effort=effort, digest=_digest(generated))
    metadata = json.dumps(saved, ensure_ascii=False, sort_keys=True).encode()
    # An old daemon must not undo an upgrade or an uninstall in progress.
    if state.get("instance") and _read_state(root)["instance"] != state["instance"]:
        return False
    if config.read_bytes() != raw:
        return False
    _commit(((target, existing, generated), (record, prior, metadata), (config, raw, updated)))
    return True


def sync_catalog(root: Path, state: dict, model: str, report: dict) -> bool:
    """True if the active model is synchronized, including unchanged repeats."""
    with _LOCK:
        try:
            return _sync(root, state, model, report)
        except (OSError, ValueError, KeyError, TypeError, RecursionError, RuntimeError):
            return False  # Optional native display must not block the actual request.


def reconnect_cc(root: Path, state: dict, model: str, report: dict) -> bool:
    """Reattach only after a paired CC Switch export for the same local profile."""
    from .codex import _parse, _read_state, provider, replace_url

    with _LOCK:
        try:
            config = Path(state["config"])
            record, target = root / RECORD, root.resolve() / CATALOG
            if any(p.is_symlink() for p in (config, record, target)):
                return False
            raw, prior, existing = config.read_bytes(), record.read_bytes(), target.read_bytes()
            saved = _metadata(prior)
            settings = _parse(raw)
            name, url = provider(raw)
            if (not re.fullmatch(r"http://127\.0\.0\.1:[0-9]+/v1/?", url)
                    or (name, url) != (state["provider"], state["upstream"])
                    or settings.get("model") != model or model != saved["model"]
                    or settings.get("model_catalog_json") != saved["original_path"]
                    or _digest(existing) != saved["digest"]):
                return False
            source = config.parent / Path(saved["original_path"]).expanduser()
            if (source.is_symlink() or source.resolve() != config.parent.resolve() / "cc-switch-model-catalog.json"):
                return False
            exported, edited = source.stat().st_mtime_ns, config.stat().st_mtime_ns
            if (min(exported, edited) <= target.stat().st_mtime_ns
                    or abs(exported - edited) > 2_000_000_000):
                return False  # A manual TOML edit alone is never a signal to reconnect.
            current = settings.get("model_reasoning_effort")
            if current is not None and current not in THRESHOLDS:
                return False
            generated, effort = _generate(source.read_bytes(), model, report, current)
            updated = replace_url(raw, name, url, state["local"])
            updated = swap_settings(updated, saved["original_path"], str(target), current, effort)
            saved.update(original_effort=current, applied_effort=effort, digest=_digest(generated))
            metadata = json.dumps(saved, ensure_ascii=False, sort_keys=True).encode()
            if ((state.get("instance") and _read_state(root)["instance"] != state["instance"])
                    or source.stat().st_mtime_ns != exported or config.read_bytes() != raw):
                return False
            _commit(((target, existing, generated), (record, prior, metadata), (config, raw, updated)))
            return True
        except (OSError, ValueError, KeyError, TypeError, RecursionError, RuntimeError):
            return False


def restore_settings(root: Path, raw: bytes) -> bytes:
    """Undo only settings still owned by this integration. The caller writes the TOML."""
    from .codex import _parse

    target = str(root.resolve() / CATALOG)
    with _LOCK:
        settings = _parse(raw)
        if settings.get("model_catalog_json") != target:
            return raw
        try:
            saved = _metadata((root / RECORD).read_bytes())
        except (OSError, KeyError, TypeError, ValueError, RecursionError):
            raise ValueError("缺少有效的自动目录恢复信息，请保留当前模型目录") from None
        if (settings.get("model") == saved["model"] and
                settings.get("model_reasoning_effort") == saved["applied_effort"]):
            return swap_settings(raw, target, saved["original_path"],
                                 saved["applied_effort"], saved["original_effort"])
        return swap_settings(raw, target, saved["original_path"])
