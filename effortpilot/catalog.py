"""Pure transformations for a separate Codex catalog and reversible settings edits."""

import json
import re
import tomllib
from codecs import BOM_UTF8

from .router import THRESHOLDS


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("模型目录含有重复字段")
    return obj


def build_catalog(raw: bytes, model: str, allowed: tuple[str, ...], verified: tuple[str, ...]) -> bytes:
    """Filter the matching row without adding levels missing from the native catalog."""
    if not allowed:
        return raw
    if not isinstance(model, str) or not model.strip() or any(
        not isinstance(levels, (list, tuple)) or any(not isinstance(x, str) for x in levels)
        for levels in (allowed, verified)
    ):
        raise ValueError("模型名称或档位无效")
    try:
        catalog = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_object)
        rows = catalog["models"]
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError
        matches = [row for row in rows if row.get("slug") == model]
        if len(matches) != 1:
            raise ValueError
        row = matches[0]
        name = row["display_name"]
        levels = row["supported_reasoning_levels"]
        if not isinstance(name, str) or not isinstance(levels, list) or not all(
            isinstance(item, dict) and isinstance(item.get("effort"), str) for item in levels
        ):
            raise ValueError
        keep = [item for item in levels if item["effort"] in allowed]
        available = {item["effort"] for item in keep}
        if not available or not available.issubset(THRESHOLDS):
            raise ValueError
        row["supported_reasoning_levels"] = keep
        if row.get("default_reasoning_level") not in available:
            row["default_reasoning_level"] = (
                "medium" if "medium" in available else max(available, key=THRESHOLDS.__getitem__)
            )
        name = re.sub(r" · 自动(?:（已验证 \d+ 档）)?\Z", "", name)
        label = f"（已验证 {len(available)} 档）" if set(allowed).issubset(verified) else ""
        row["display_name"] = f"{name} · 自动{label}"
        return (json.dumps(catalog, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
    except (KeyError, ValueError, TypeError, RecursionError):
        raise ValueError("无法为指定模型生成目录，请检查模型名称和支持的档位") from None


def _replace_scalar(text: str, config: dict, key: str, old: str, new: str) -> str:
    if not all(isinstance(v, str) and v.strip() for v in (old, new)) or config.get(key) != old:
        raise ValueError(f"{key} 缺失或已更改，拒绝覆盖")
    if old == new:
        return text
    # Only direct string assignments. A line inside a multiline literal or
    # another table cannot pass the full-document check below.
    pattern = (
        rf"""^[ \t]*(?:{key}|"{key}"|'{key}')[ \t]*=[ \t]*"""
        r"""(?P<value>"(?:[^"\\\r\n]|\\.)*"|'[^'\r\n]*')[ \t]*(?:#[^\r\n]*)?\r?$"""
    )
    expected = {**config, key: new}
    for match in re.finditer(pattern, text, re.MULTILINE):
        value = json.dumps(new, ensure_ascii=False).replace("\x7f", "\\u007f")
        if match["value"].startswith("'") and "'" not in new:
            value = f"'{new}'"
        candidate = text[:match.start("value")] + value + text[match.end("value"):]
        try:
            if tomllib.loads(candidate) == expected:
                config[key] = new
                return candidate
        except tomllib.TOMLDecodeError:
            continue
    raise ValueError(f"无法安全定位顶层 {key}，拒绝覆盖")


def swap_settings(raw: bytes, old_path: str, new_path: str, old_effort: str | None = None,
                  new_effort: str | None = None) -> bytes:
    """Replace only the expected top-level settings, preserving comments and line endings."""
    if (old_effort is None) != (new_effort is None):
        raise ValueError("请同时提供原档位和新档位")
    text = raw.decode("utf-8-sig")
    try:
        config = tomllib.loads(text)
        text = _replace_scalar(text, config, "model_catalog_json", old_path, new_path)
        if old_effort is not None:
            text = _replace_scalar(text, config, "model_reasoning_effort", old_effort, new_effort)
        return (BOM_UTF8 if raw.startswith(BOM_UTF8) else b"") + text.encode()
    except (tomllib.TOMLDecodeError, RecursionError):
        raise ValueError("无法解析 Codex 配置，拒绝覆盖") from None
