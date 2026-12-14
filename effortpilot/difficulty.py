"""Deterministic difficulty estimates. Only fixed labels are returned to callers."""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Assessment:
    score: int
    reasons: tuple[str, ...]


_TRANSFORM = (
    r"翻译|译成|译为|润色|总结|摘要|概括|提取|格式化|改写|排版|错别字|拼写|重命名|改名|"
    r"\b(?:translate|summari[sz]e|proofread|rephrase|rewrite|format|rename|typos?|spelling)\b"
)
_SIMPLE = (
    r"打招呼|是什么|什么是|什么意思|只回[答复]|一句话|"
    r"\b(?:hello world|what (?:is|are)|define|reply (?:only|with))\b|"
    r"^(?:你好|谢谢|hi|hello|hey|thanks)\W*$|^[\d +*/.()=?？-]+$"
)
_IMPLEMENT = (
    r"实现|修[复改]|编写|开发|创建|增加|添加|写一|写个|做一|做个|部署|"
    r"\b(?:implement|fix|build|develop|write|create|add|deploy)\b"
)
_COMPLEX = (
    ("故障排查", r"排查|定位|诊断|调试|根因|偶发|崩溃|内存泄漏|"
     r"\b(?:debug|diagnose|investigate|troubleshoot|root cause|intermittent|memory leak|crash)\b"),
    ("系统设计或重构", r"架构|系统设计|设计.{0,15}(?:系统|方案|平台|数据库|接口)|重构|跨模块|"
     r"\b(?:architect(?:ure)?|design|refactor|cross-module)\b"),
    ("并发或分布式", r"并发|分布式|死锁|竞态|跨区域|多线程|一致性|"
     r"\b(?:concurren(?:t|cy)|distributed|deadlocks?|race conditions?|multi-?threaded|consistency)\b"),
    ("迁移或兼容性", r"迁移|向[前后]兼容|兼容旧|\b(?:migrat(?:e|ion|ing)|backwards? compatib\w*)\b"),
    ("性能或算法推理", r"性能优化|优化性能|复杂度|推导|证明|最优解|瓶颈|"
     r"\b(?:bottlenecks?|time complexity|prove|proof|optimi[sz]e performance)\b"),
)
_SENSITIVE = (
    r"生产(?:环境|库|数据库|系统)|线上|零停机|不停机|无停机|支付|资金|回滚|不可逆|"
    r"\b(?:production|zero[ -]downtime|no downtime|payments?|rollback|irreversible)\b"
)
_INCIDENT = (
    r"数据(?:丢失|损坏|泄露)|误删|重复扣款|线上故障|服务中断|"
    r"(?:清空|删除).{0,8}(?:生产库|生产数据库|线上数据)|"
    r"\b(?:drop|delete|wipe) (?:the )?production database\b|"
    r"\b(?:data (?:loss|corruption|breach)|outage|double[ -]charg\w*|duplicate charges?)\b"
)
_STEPS = r"然后|再(?:写|做|把|用|将|加|实现|运行|检查)|最后|接着|\b(?:then|finally|next)\b"
_ITEM = r"(?m)^[ \t]*(?:[-*]|\d+[.)、])[ \t]*\S"
_CONSTRAINT = r"必须|不能|不得|不允许|确保|保证|\b(?:must|without|ensure|preserve)\b"


def _instructions(task: str) -> str:
    # Ignore Markdown examples, quoted material and fenced code. A pasted
    # document below a translation/formatting instruction isn't another task.
    text = " ".join(re.split(r"~~~|```", task)[::2])
    text = re.sub(r"(?m)^[ \t]*>.*$", " ", text)
    text = re.sub(r'`[^`\n]*`|"[^"\n]*"|“[^“”\n]*”|「[^「」\n]*」', " ", text)
    text = text.strip().casefold()
    header = re.split(r"[:：\n]", text, maxsplit=1)[0]
    if re.search(_TRANSFORM, header) and not re.search(_ITEM, header):
        return header
    return text


def assess(task: str) -> Assessment:
    """Estimate required reasoning on a 0–100 scale, independent of model price."""
    if not task.strip():
        raise ValueError("任务内容不能为空")
    text = _instructions(task)
    reasons = [label for label, pattern in _COMPLEX if re.search(pattern, text)]
    incident = re.search(_INCIDENT, text)
    sensitive = re.search(_SENSITIVE, text)
    implement = re.search(_IMPLEMENT, text)
    transform = re.search(_TRANSFORM, text)
    simple = re.search(_SIMPLE, text)

    # Asking for the definition of a technical term is usually inexpensive.
    if simple and not implement and len(reasons) == 1 and not re.search(
        r"根因|排查|诊断|root cause|diagnose|investigate", text
    ):
        reasons.clear()
    if reasons:
        score = 52 + 9 * (len(reasons) - 1)
    elif (transform or simple) and (
        not implement or re.search(r"错别字|拼写|\b(?:typos?|spelling|hello world)\b", text)
    ):
        score = 12
        reasons.append("简单问答或文本处理")
    elif implement:
        score = 34
        reasons.append("常规实现")
    else:
        score = 30
        reasons.append("常规任务")

    if incident:
        score = max(78, score + 20)
        reasons.append("涉及严重故障或数据风险")
    elif sensitive and score > 12:
        score = max(56, score + 17)
        reasons.append("涉及生产环境或关键操作")

    # Count explicit steps, not characters or repeated technical keywords.
    steps = max(len(re.findall(_ITEM, text)), 1 + len(re.findall(_STEPS, text)))
    if steps >= 2:
        score += min(21, 7 * (steps - 1))
        reasons.append("包含多个步骤")
    if len(re.findall(_CONSTRAINT, text)) >= 2:
        score += 7
        reasons.append("需要同时满足多项约束")

    return Assessment(min(100, score), tuple(reasons))
