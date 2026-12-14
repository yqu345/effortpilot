"""Recognize explicit effort instructions at the start of the user's first line."""

import re


_PREF_ALIASES = {
    "最高": "highest", "最低": "lowest", "maximum": "highest", "minimum": "lowest",
    "低": "low", "中": "medium", "中等": "medium", "高": "high", "超高": "xhigh",
}
_PREF_LEVEL = (
    r"(none|minimal|lowest|low|medium|highest|high|xhigh|maximum|max|ultra|minimum|"
    r"最高|最低|超高|中等|低|中|高)"
)
_PREF_ZH = r"(?:请(?:你)?\s*)?(?:(?:本次|这次|本轮|这轮)\s*)?(?:请|麻烦(?:你)?)?\s*"
_PREF_EN = r"(?:please\s+)?"
_PREF_TAG = re.compile(rf"\[\s*effort\s*[=:：]\s*{_PREF_LEVEL}\s*\]")
_PREF_COMMANDS = (
    re.compile(_PREF_ZH + r"(?:使用|用|选择|采用|切换到)\s*" + _PREF_LEVEL
               + r"\s*(?:(?:档位?|级别?|强度)?\s*的?\s*(?:推理|思考)(?:强度|模式|档位)?|档位?)"),
    re.compile(_PREF_ZH + r"(?:(?:将|把)\s*)?(?:思考|推理)(?:强度|档位|等级|级别)\s*"
               + r"(?:(?:设置?|调|改)[为到成]|切换到|选择|使用|用|[=:：])\s*"
               + _PREF_LEVEL + r"(?:\s*档位?)?"),
    re.compile(_PREF_EN + r"use\s+(?:the\s+)?" + _PREF_LEVEL + r"\s+(?:reasoning|thinking)\s+effort"),
    re.compile(_PREF_EN + r"(?:set\s+(?:the\s+)?reasoning\s+effort\s+to\s+(?:the\s+)?"
               + r"|reasoning\s+effort\s*[=:：]\s*)" + _PREF_LEVEL),
)
_PREF_SEPARATOR = re.compile(
    r"\s*(?:$|[,，。:：!！;；]|\.(?!\w)|\b(?:to|for)\s+|"
    r"(?=(?:来|并)?(?:帮我|请|回答|分析|检查|修复|解决|处理|完成|编写|给我)))"
)
_PREF_MENTION = re.compile(
    r"(?:[?？]|\(|\[|https?://|什么意思|是什么|是指|表示|代表|怎么翻译|如何翻译|"
    r"这(?:个词|句话|条指令|种写法)|示例|例如|举例|文档|不要|不用|别用|改用|还是|或者|"
    r"(?:means?|example|documentation|instead|or|not|is|what does|do not|don't)\b)"
)


def requested_level(task: str) -> str | None:
    """Return a canonical level or a model-relative highest/lowest preference."""
    # Only inspect a short prefix. Never search the body, quoted passages or code.
    lines = task[:512].lstrip("\r\n").splitlines()
    if not lines or lines[0].startswith(("    ", "\t")):
        return None
    line = " ".join(lines[0].lower().split())
    match = _PREF_TAG.match(line)
    if match:
        rest = line[match.end():]
    else:
        for pattern in _PREF_COMMANDS:
            match = pattern.match(line)
            if match:
                break
        if not match:
            return None
        separator = _PREF_SEPARATOR.match(line, match.end())
        if not separator:
            return None
        rest = line[separator.end():]
    if _PREF_MENTION.match(rest.lstrip(" ,，。:：!！;；.")):
        return None
    level = match.group(1)
    return _PREF_ALIASES.get(level, level)
