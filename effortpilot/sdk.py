"""Opt-in, per-client integration with the OpenAI Python SDK."""

import asyncio
import inspect
from functools import wraps
from typing import TypeVar

from .router import Router

Client = TypeVar("Client")
_MISSING = object()


class _Hook:
    def __init__(self, resource, api, policy):
        self.policy = policy
        self.resource = resource
        self.previous = vars(resource).get("create", _MISSING)
        original = resource.create

        def route(kwargs):
            current = self.policy
            if current is None:  # An alias retained after uninstrumentation.
                return kwargs
            router, override = current
            return router.route(kwargs, api, override=override)[0]

        # SDK method decorators may expose a sync function around an async one.
        if inspect.iscoroutinefunction(original) or inspect.iscoroutinefunction(inspect.unwrap(original)):
            @wraps(original)
            async def create(*args, **kwargs):
                routed = await asyncio.to_thread(route, kwargs)
                return await original(*args, **routed)
        else:
            @wraps(original)
            def create(*args, **kwargs):
                return original(*args, **route(kwargs))

        create.__effortpilot__ = self
        self.create = create
        resource.create = create

    def restore(self):
        self.policy = None
        if self.previous is _MISSING:
            del self.resource.create
        else:
            self.resource.create = self.previous


def _resources(client):
    responses = getattr(client, "responses", None)
    completions = getattr(getattr(client, "chat", None), "completions", None)
    for resource, api in ((responses, "responses"), (completions, "chat")):
        create = getattr(resource, "create", None)
        if not callable(create) or isinstance(resource, type):
            continue
        hook = getattr(create, "__effortpilot__", None)
        if not isinstance(hook, _Hook) or hook.resource is not resource or hook.create is not create:
            hook = None
        yield resource, api, hook


def instrument(client: Client, router: Router | None = None, *, override: bool = False) -> Client:
    """Route create() calls on this client. Repeating the call replaces the policy."""
    resources = list(_resources(client))
    if not resources:
        raise TypeError("客户端需要提供 responses.create 或 chat.completions.create")
    policy = (router if router is not None else Router(), override)
    added = []
    try:
        for resource, api, hook in resources:
            if hook is None:
                added.append(_Hook(resource, api, policy))
    except Exception:
        for hook in added:
            hook.restore()
        raise
    for _, _, hook in resources:
        if hook is not None:
            hook.policy = policy
    return client


def uninstrument(client: Client) -> Client:
    """Restore the client's original methods without changing other clients."""
    for _, _, hook in _resources(client):
        if hook is not None:
            hook.restore()
    return client
