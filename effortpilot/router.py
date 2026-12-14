"""Turn task complexity and relative model price into a supported effort."""

import json
import math
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path

from .difficulty import assess
from .payload import apply_effort, can_set_effort, extract_task, patches
from .preference import requested_level
from .pricing import PriceSheet

# Thresholds are absolute so adding a higher level never changes simpler tasks.
THRESHOLDS = {"none": 0, "minimal": 8, "low": 12, "medium": 23, "high": 48,
              "xhigh": 73, "max": 90, "ultra": 97}
BASIC = ("low", "medium", "high")
EXTENDED = (*BASIC, "xhigh")
BUILTINS = {
    "demo-model": EXTENDED,
    "o3": BASIC, "o3-mini": BASIC, "o4-mini": BASIC,
    "gpt-5": BASIC, "gpt-5-mini": BASIC, "gpt-5-nano": BASIC, "gpt-5.1": BASIC,
    "gpt-5.2": EXTENDED, "gpt-5.4": EXTENDED, "gpt-5.5": EXTENDED,
    "gpt-6.3-astra": (*EXTENDED, "max", "ultra"),
}


def _levels(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)) or any(
        not isinstance(v, str) or v not in THRESHOLDS for v in raw
    ):
        raise ValueError(f"levels 应为数组，可选值为 {', '.join(THRESHOLDS)}")
    return tuple(level for level in THRESHOLDS if level in raw)


def _multiplier(value: object) -> float:
    try:
        if type(value) in (int, float) and value >= 0 and math.isfinite(value):
            return float(value)
    except OverflowError:
        pass
    raise ValueError("倍率必须是非负有限数字")


def _catalog(path: Path) -> dict[str, tuple[str, ...]]:
    """Only use exact model names and their advertised reasoning levels."""
    try:
        rows = json.loads(path.read_text(encoding="utf-8-sig"))["models"]
        if not isinstance(rows, list):
            raise TypeError
        return {
            row["slug"]: _levels([item["effort"] for item in row["supported_reasoning_levels"]
                                  if item["effort"] in THRESHOLDS])
            for row in rows if "supported_reasoning_levels" in row
        }
    except (OSError, TypeError, KeyError, ValueError, RecursionError):
        raise ValueError("无法读取模型目录，请检查 models 和 supported_reasoning_levels") from None


@dataclass(frozen=True)
class Decision:
    model: str
    score: int
    adjusted_score: int
    effort: str | None
    multiplier: float
    source: str
    levels: tuple[str, ...]
    reasons: tuple[str, ...]
    warnings: tuple[str, ...]
    preferred: str | None = None

    def to_dict(self) -> dict:
        return {**asdict(self), "patch": patches(self.effort)}


class Router:
    """A reusable router. Only the optional pricing sheet uses the network."""

    def __init__(self, *, models: dict | None = None, default_levels=None,
                 pricing_source: str | None = None, cache_seconds: int = 300,
                 catalog: str | None = None):
        if type(cache_seconds) is not int or not 0 <= cache_seconds <= 86400:
            raise ValueError("cache_seconds 应为 0 到 86400 之间的整数")
        self.prices = PriceSheet(pricing_source, cache_seconds) if pricing_source else None
        self.default_levels = _levels(default_levels) if default_levels is not None else ()
        self.profiles = dict(BUILTINS)
        self.configured_levels = set()
        if catalog:
            self.profiles.update(_catalog(Path(catalog).expanduser()))
        self.ratios = {}
        self.preferences = {}
        if models is not None and not isinstance(models, dict):
            raise ValueError("models 应为模型配置表")
        for name, profile in (models or {}).items():
            if not isinstance(profile, dict) or profile.keys() - {"levels", "multiplier", "preferred_effort"}:
                raise ValueError("模型配置只支持 levels、multiplier 和 preferred_effort")
            if "preferred_effort" in profile:
                value = profile["preferred_effort"]
                if not isinstance(value, str) or value not in THRESHOLDS:
                    raise ValueError("preferred_effort 需要是有效档位")
                self.preferences[name] = value
                self.profiles.setdefault(name, (value,))
            if "levels" in profile:
                self.profiles[name] = _levels(profile["levels"])
                self.configured_levels.add(name)
            if "multiplier" in profile:
                self.ratios[name] = _multiplier(profile["multiplier"])

    @classmethod
    def from_toml(cls, path: str | Path) -> "Router":
        file = Path(path).expanduser().resolve()
        config = tomllib.loads(file.read_text(encoding="utf-8-sig"))
        extra = config.keys() - {"pricing_source", "cache_seconds", "models",
                                 "default_levels", "catalog"}
        if extra:
            raise ValueError("未知配置项 " + ", ".join(sorted(extra)))
        for name in ("pricing_source", "catalog"):
            if name in config:
                raw = config[name]
                if not isinstance(raw, str) or not raw.strip():
                    raise ValueError(f"{name} 应为非空路径或地址")
                if "://" not in raw:
                    config[name] = str(file.parent / Path(raw).expanduser())
        return cls(**config)

    def _price(self, model, supplied, warnings):
        if supplied is not None:
            return _multiplier(supplied), "手动指定"
        if model in self.ratios:
            return self.ratios[model], "模型配置"
        if self.prices:
            try:
                value = self.prices.lookup(model)
                if value is not None:
                    if self.prices.source.startswith("ccswitch://"):
                        return value, "CC Switch 单价折算"
                    return value, "自动读取倍率表"
                warnings.append("倍率表中没有适用的模型倍率，按 1× 估算。")
            except ValueError:
                warnings.append("读取倍率表失败，按 1× 估算。")
        else:
            warnings.append("未配置倍率，按 1× 估算。")
        return 1.0, "默认估算"

    def decide(self, task: str, model: str = "demo-model", *,
               multiplier: float | None = None, levels=None, client_effort=None) -> Decision:
        if not isinstance(model, str) or not model.strip() or len(model) > 512:
            raise ValueError("请提供有效的模型名")
        if not isinstance(task, str):
            raise ValueError("任务内容应为文本")
        assessment = assess(task)
        score = assessment.score
        reasons = list(assessment.reasons)
        warnings = []
        ratio, source = self._price(model, multiplier, warnings)
        supported = (_levels(levels) if levels is not None
                     else self.profiles.get(model, self.default_levels))

        delta = 16 if ratio == 0 else max(-16, min(16, round(-10 * math.log2(ratio))))
        adjusted = min(100, max(0, score + delta))
        if score < 23:
            adjusted = min(score, adjusted)
        if score >= 73:
            adjusted = max(48, adjusted)
        if adjusted != score:
            reasons.append(f"倍率 {ratio:g}×，选档分数从 {score} 调整为 {adjusted}")
        elif score < 23 and ratio < 1:
            reasons.append("简单任务不会因低倍率升档")

        effort = None
        instruction = requested_level(task)
        if client_effort is not None and (not isinstance(client_effort, str) or client_effort not in THRESHOLDS):
            raise ValueError("客户端档位无效")
        preferred = instruction or client_effort or self.preferences.get(model)
        if task.lstrip().lower().startswith("[effort=auto]"):
            preferred = None
            reasons.append("本次任务指定自动选档")
        if supported and preferred:
            if preferred in ("highest", "lowest"):
                preferred = supported[-1] if preferred == "highest" else supported[0]
            effort = next((level for level in reversed(supported)
                           if THRESHOLDS[level] <= THRESHOLDS[preferred]), supported[0])
            origin = "本次任务指定" if instruction else "客户端选择" if client_effort else "模型配置指定"
            reasons.append(f"{origin} {preferred}")
            if preferred != effort:
                warnings.append(f"{preferred} 不可用，改用 {effort}。")
        elif supported:
            ceiling = max((i for i, key in enumerate(THRESHOLDS)
                           if THRESHOLDS[key] <= adjusted), default=0)
            if score >= 73 and any(THRESHOLDS[k] >= 48 for k in supported):
                supported_for_task = [k for k in supported if THRESHOLDS[k] >= 48]
            else:
                supported_for_task = supported
            order = list(THRESHOLDS)
            effort = min(supported_for_task, key=lambda k: abs(order.index(k) - ceiling))
            if effort != order[ceiling]:
                reasons.append(f"按模型可用档位选择 {effort}")
        else:
            warnings.append("模型没有已知可用档位，保留原请求。可在配置中设置 levels。")
        return Decision(model, score, adjusted, effort, ratio, source, supported,
                        tuple(reasons), tuple(warnings), preferred)

    def route(self, body: dict, api: str, *, override: bool = False,
              multiplier: float | None = None, levels=None, client_effort=None) -> tuple[dict, Decision | None]:
        """Return a new request and optional decision. Never edit a request in place."""
        if api not in ("responses", "chat") or not isinstance(body, dict):
            raise ValueError("需要 responses 或 chat 格式的 JSON 对象")
        task = extract_task(body, api)
        model = body.get("model")
        if (not task or not isinstance(model, str) or not model.strip()
                or not can_set_effort(body, api, override=override)):
            return apply_effort(body, api, None), None
        choice = self.decide(task, model, multiplier=multiplier, levels=levels,
                             client_effort=client_effort)
        return apply_effort(body, api, choice.effort, override=override), choice
