"""Extract user text and set reasoning effort without mutating request payloads."""

from typing import Literal

Api = Literal["responses", "chat"]


def _text(content: object) -> str | None:
    if isinstance(content, str):
        return content.strip() or None
    if not isinstance(content, list):
        return None
    parts = []
    for part in content:
        if isinstance(part, dict) and part.get("type") in ("text", "input_text"):
            value = part.get("text")
            if isinstance(value, str) and value.strip():
                parts.append(value.strip())
    return "\n".join(parts) or None


def extract_task(body: dict, api: Api) -> str | None:
    """Read only the newest user turn, even when that turn contains no text."""
    if not isinstance(body, dict):
        return None
    messages = body.get("input" if api == "responses" else "messages")
    if api == "responses" and isinstance(messages, str):
        return _text(messages)
    if isinstance(messages, list):
        for message in reversed(messages):
            if isinstance(message, dict) and message.get("role") == "user":
                if message.get("type", "message") != "message":
                    return None
                return _text(message.get("content"))
    return None


def _persistent(reasoning) -> bool:
    experimental = reasoning.get("experimental") if isinstance(reasoning, dict) else None
    return isinstance(experimental, dict) and "persistent" in experimental


def _target(body: dict, api: Api, override: bool) -> tuple[bool, int | None]:
    """Return whether routing is allowed and the turn index, or None for top level."""
    if api == "chat":
        return (override or body.get("reasoning_effort", "auto") == "auto"), None
    reasoning = body.get("reasoning", {})
    persistent = _persistent(reasoning)
    items = body.get("input")
    if isinstance(items, list):
        last_user = last_update = -1
        agents = set()
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            if isinstance(item.get("agent_id"), str):
                agents.add(item["agent_id"])
            if item.get("role") == "user" and item.get("type", "message") == "message":
                last_user = index
            if item.get("type") == "configuration_update":
                update = item.get("reasoning")
                persistent = persistent or _persistent(update)
                if isinstance(update, dict) and "effort" in update:
                    last_update = index
        if last_update >= 0:
            # Rewriting the initial settings would change the interpretation of history.
            allowed = override and not persistent and len(agents) <= 1 and last_user > last_update
            return allowed, last_user
    automatic = isinstance(reasoning, dict) and reasoning.get("effort", "auto") == "auto"
    return not persistent and (override or automatic), None


def can_set_effort(body: dict, api: Api, *, override: bool = False) -> bool:
    return _target(body, api, override)[0]


def _update_turn(items: list, index: int, effort: str) -> list:
    result = items.copy()
    previous = items[index - 1]
    if (isinstance(previous, dict) and previous.get("type") == "configuration_update"
            and isinstance(previous.get("reasoning", {}), dict)):
        reasoning = {**previous.get("reasoning", {}), "effort": effort}
        result[index - 1] = {**previous, "reasoning": reasoning}
    else:
        result.insert(index, {"type": "configuration_update", "reasoning": {"effort": effort}})
    return result


def apply_effort(body: dict, api: Api, effort: str | None, *, override: bool = False) -> dict:
    """Copy only the edited objects. A missing decision clears only an auto placeholder."""
    result = body.copy()
    allowed, index = _target(body, api, override)
    if index is not None:
        if allowed and effort is not None:
            result["input"] = _update_turn(body["input"], index, effort)
        return result
    if not allowed:
        effort = None
    if api == "responses":
        reasoning = body.get("reasoning", {})
        if not isinstance(reasoning, dict):
            if not override or effort is None:
                return result
            reasoning = {}
        target = reasoning.copy()
        key = "effort"
    else:
        target = result
        key = "reasoning_effort"

    if target.get(key) == "auto":
        del target[key]
    if effort is not None:
        target[key] = effort

    if api == "responses":
        if target:
            result["reasoning"] = target
        elif reasoning:
            # Only the placeholder existed, so omit the entire empty section.
            del result["reasoning"]
    return result


def patches(effort: str | None) -> dict:
    return {api: apply_effort({}, api, effort) for api in ("responses", "chat")}
