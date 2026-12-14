"""Route with per-channel evidence and summarize only the most recent request."""

import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .cost import Cost, quote
from .evidence import Evidence, channel
from .meter import Observation
from .payload import can_set_effort
from .router import THRESHOLDS, Router


def _name(value):
    if isinstance(value, str) and re.fullmatch(r"[\w.+:/@#~\[\]-]{1,512}", value):
        return value
    return ""


def _advertised(raw):
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    if not isinstance(payload, dict):
        return {}
    rows = payload.get("models", payload.get("data"))
    if not isinstance(rows, list):
        return {}
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = _name(row.get("slug", row.get("id")))
        for key in ("supported_reasoning_levels", "supported_reasoning_efforts", "reasoning_efforts"):
            items = row.get(key)
            if not name or not isinstance(items, list):
                continue
            found = [item.get("effort") if isinstance(item, dict) else item for item in items]
            levels = tuple(k for k in THRESHOLDS if k in found)
            if levels or not items:
                result[name] = levels
            break
    return result


def _requested(body, api):
    if api == "chat":
        value = body.get("reasoning_effort")
    else:
        reasoning = body.get("reasoning")
        value = reasoning.get("effort") if isinstance(reasoning, dict) else None
        items = body.get("input")
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and item.get("type") == "configuration_update":
                    update = item.get("reasoning")
                    if isinstance(update, dict) and "effort" in update:
                        value = update["effort"]
    return value if isinstance(value, str) and value in THRESHOLDS else None


def _omit(body, api):
    """Omit a known-bad top-level parameter, without editing historical updates."""
    if api == "chat":
        return {k: v for k, v in body.items() if k != "reasoning_effort"}
    items = body.get("input")
    if isinstance(items, list) and any(isinstance(i, dict) and i.get("type") == "configuration_update"
                                       for i in items):
        return body
    result = body.copy()
    reasoning = result.pop("reasoning", {})
    if isinstance(reasoning, dict):
        keep = {k: v for k, v in reasoning.items() if k != "effort"}
        if keep:
            result["reasoning"] = keep
        return result
    return body


@dataclass(frozen=True)
class Ticket:
    number: int
    scope: str
    api: str
    model: str
    requested: str | None
    multiplier: float | None
    started: float
    preferred: str | None = None


class Live:
    def __init__(self, router: Router, upstream: str, *, root: Path | None = None,
                 model: str = "", cc: Path | None = None, on_change=None):
        self.router = router
        self.upstream = upstream
        self.model = _name(model)
        self.presets = ()
        self.cc = cc
        self.installed = root is not None
        self.on_change = on_change
        self.evidence = Evidence(root / "evidence.json" if root else None)
        self.lock = threading.RLock()
        self.sequence = self.active = 0
        self.advertised = {}
        self.latest = {}
        self.display = {}
        self.default_scope = self.scope()
        self.refresh(self.default_scope)

    def scope(self, headers=None):
        base = channel(self.upstream, self.cc)
        if self.cc is not None or not headers:
            return base
        # Do not share a gateway's model lists or observed levels across accounts.
        fields = tuple(headers.get(k, "") for k in ("Authorization", "OpenAI-Organization",
                                                     "OpenAI-Project", "ChatGPT-Account-Id"))
        if not any(fields):
            return base
        return hashlib.sha256(json.dumps([base, *fields]).encode()).hexdigest()

    def report(self, scope, api, model):
        model = _name(model)
        candidates = self.router.profiles.get(model, self.router.default_levels)
        with self.lock:
            announced = self.advertised.get(scope, {}).get(model)
        if announced is not None:
            if model in self.router.configured_levels:
                candidates = tuple(k for k in candidates if k in announced)
            else:
                candidates = announced
        return self.evidence.report(Evidence.key(scope, api, model), candidates)

    def discover(self, scope, raw):
        listings = _advertised(raw)
        if listings:
            with self.lock:
                self.advertised[scope] = listings
                if len(self.advertised) > 64:
                    del self.advertised[next(iter(self.advertised))]
            if self.model and scope == self.scope():
                self.refresh(scope)

    def refresh(self, scope):
        """Keep badge reads in memory. No disk access from the UI thread."""
        report = self.report(scope, "responses", self.model)
        with self.lock:
            if scope != self.default_scope:
                self.default_scope = scope
                self.latest.clear()
            self.display = dict(phase="ready", model=self.model, **report)
            latest = self.latest.get(scope)
            if latest and latest.get("model") == self.model and latest.get("api") == "responses":
                latest.pop("unsupported_parameter", None)
                latest.update(report)
        if self.model and self.on_change:
            try:
                self.on_change(self.model, report)
            except (OSError, ValueError, RecursionError):
                pass  # Optional catalog integration must never break inference.

    def status(self, scope=None):
        with self.lock:
            key = self.default_scope if scope is None else scope
            info = self.latest.get(key)
            if scope is None and self.installed and self.latest:
                info = max(self.latest.values(), key=lambda item: item["sequence"])
            if info is None:
                info = self.display if key == self.default_scope else dict(phase="ready", model="")
            return dict(info, active=self.active)

    def route(self, body, api, override, scope):
        model = _name(body.get("model"))
        report = self.report(scope, api, model)
        client_effort = _requested(body, api)
        # Codex also includes its startup preset when the user made no selection.
        if (not self.presets or model != self.model or api != "responses" or not override
                or client_effort in self.presets or client_effort not in report["levels"]):
            client_effort = None
        updated, choice = self.router.route(body, api, override=override, levels=report["levels"],
                                            client_effort=client_effort)
        requested = _requested(updated, api)
        if (override and requested and not report["levels"] and can_set_effort(body, api, override=True)
                and (requested in report["candidates"] or model in self.advertised.get(scope, {})
                     or report.get("unsupported_parameter"))):
            updated = _omit(updated, api)
            requested = _requested(updated, api)
        ticket = self.begin(scope, api, model, requested, choice.multiplier if choice else None,
                            choice.preferred if choice else None)
        return updated, choice, ticket

    def begin(self, scope, api, model, requested, multiplier=None, preferred=None):
        if self.cc and scope != self.default_scope:
            self.refresh(scope)
        report = self.report(scope, api, model)
        with self.lock:
            self.sequence += 1
            self.active += 1
            ticket = Ticket(self.sequence, scope, api, model, requested, multiplier, time.time(), preferred)
            self.latest[scope] = dict(report, sequence=ticket.number, phase="sending",
                                      model=model, api=api, requested=requested, effort=requested,
                                      confirmed=False, preferred=preferred, multiplier=multiplier, cost_source="unknown",
                                      usd=None, input_tokens=None, output_tokens=None)
            if len(self.latest) > 64:
                del self.latest[next(iter(self.latest))]
            return ticket

    def finish(self, ticket: Ticket, obs: Observation, status: int):
        finished = time.time()
        same_channel = not self.cc or ticket.scope == self.scope()
        same_model = not obs.model or obs.model == ticket.model
        done = 200 <= status < 300 and obs.completed
        if ticket.model and same_channel and same_model:
            key = Evidence.key(ticket.scope, ticket.api, ticket.model)
            self.evidence.record(key, ticket.requested, obs, status, at=finished)
        cost = Cost(None, "unknown")
        if self.cc and same_channel and same_model and 200 <= status < 300:
            cost = quote(self.cc, ticket.model, obs.input_tokens, obs.output_tokens,
                         obs.cached_tokens, ticket.started, finished=finished,
                         cache_write_tokens=obs.cache_write_tokens, service_tier=obs.service_tier)
        report = self.report(ticket.scope, ticket.api, ticket.model)
        result = dict(report, sequence=ticket.number, phase="done" if done else "failed",
                      status=status, model=ticket.model, response_model=obs.model, api=ticket.api,
                      requested=ticket.requested, preferred=ticket.preferred, reported=obs.effort, completed=done,
                      rejected_effort=obs.rejected_effort,
                      confirmed=bool(done and obs.effort and same_channel and same_model),
                      effort=obs.effort if done and obs.effort and same_channel and same_model else ticket.requested,
                      multiplier=ticket.multiplier, input_tokens=obs.input_tokens,
                      output_tokens=obs.output_tokens, cached_tokens=obs.cached_tokens,
                      usd=cost.usd, cost_source=cost.source)
        with self.lock:
            self.active -= 1
            if self.latest.get(ticket.scope, {}).get("sequence") == ticket.number:
                self.latest[ticket.scope] = result
        if (self.model and ticket.model == self.model and ticket.api == "responses"
                and same_channel and ticket.scope == self.default_scope):
            self.refresh(ticket.scope)
        return result
