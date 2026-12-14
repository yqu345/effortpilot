import inspect
import unittest
from functools import wraps
from threading import get_ident
from types import SimpleNamespace
from unittest.mock import patch

from effortpilot import Router
from effortpilot.sdk import instrument, uninstrument


class Resource:
    def __init__(self):
        self.calls = []
        self.stream = iter(["event"])

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self.stream if kwargs.get("stream") else kwargs


def decorated(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        return fn(*args, **kwargs)
    return wrapper


class AsyncResource(Resource):
    @decorated
    async def create(self, **kwargs):
        return super().create(**kwargs)


def client_with(resource=Resource):
    return SimpleNamespace(responses=resource(), chat=SimpleNamespace(completions=resource()))


REQUEST = {"input": "写一个去重函数", "model": "demo-model"}
CHAT = {"messages": [{"role": "user", "content": "翻译成英文：早安"}], "model": "demo-model"}


class InstrumentTests(unittest.TestCase):
    def test_one_client_only_stream_and_arguments_preserved(self):
        client, untouched = client_with(), client_with()
        self.assertIs(instrument(client), client)
        reasoning = {"summary": "auto"}
        options = {"reasoning": reasoning, "stream": True, "timeout": 23}
        stream = client.responses.create(**REQUEST, **options)
        self.assertIs(stream, client.responses.stream)
        self.assertEqual(next(stream), "event")
        self.assertEqual(client.responses.calls, [
            {**REQUEST, **options, "reasoning": {"summary": "auto", "effort": "medium"}}
        ])
        self.assertEqual(reasoning, {"summary": "auto"})
        self.assertEqual(client.chat.completions.create(**CHAT), {**CHAT, "reasoning_effort": "low"})
        self.assertEqual(untouched.responses.create(**REQUEST), REQUEST)

    def test_reinstall_updates_policy_without_stacking_and_restore_is_idempotent(self):
        first, second = Router(), Router(models={"demo-model": {"multiplier": 4}})
        client = instrument(client_with(), first)
        alias = client.responses.create
        explicit = {"effort": "high"}
        self.assertEqual(alias(**REQUEST, reasoning=explicit)["reasoning"], explicit)
        with patch.object(first, "route", wraps=first.route) as old_route:
            instrument(client, second, override=True)
            self.assertEqual(alias(**REQUEST, reasoning=explicit)["reasoning"], {"effort": "low"})
            old_route.assert_not_called()
        self.assertIs(uninstrument(client), client)
        uninstrument(client)
        self.assertNotIn("create", vars(client.responses))
        self.assertEqual(client.chat.completions.create(**CHAT), CHAT)
        self.assertEqual(alias(**REQUEST), REQUEST)

    def test_only_one_resource_and_existing_instance_method(self):
        def original(**kwargs):
            return kwargs

        client = SimpleNamespace(responses=SimpleNamespace(create=original))
        instrument(client)
        self.assertEqual(client.responses.create(**REQUEST)["reasoning"]["effort"], "medium")
        self.assertIs(uninstrument(client).responses.create, original)
        with self.assertRaises(TypeError):
            instrument(object())

    def test_failed_install_rolls_back_other_resource(self):
        class ReadOnly:
            @property
            def create(self):
                return lambda **kwargs: kwargs

        client = client_with()
        client.chat.completions = ReadOnly()
        with self.assertRaises(AttributeError):
            instrument(client)
        self.assertEqual(client.responses.create(**REQUEST), REQUEST)


class AsyncInstrumentTests(unittest.IsolatedAsyncioTestCase):
    async def test_decorated_async_sdk_offloads_pricing_and_returns_same_stream(self):
        router = Router(pricing_source="https://example.invalid/prices")
        client = instrument(client_with(AsyncResource), router)
        loop_thread = get_ident()

        def lookup(model):
            self.assertNotEqual(get_ident(), loop_thread)
            return 4

        with patch.object(router.prices, "lookup", side_effect=lookup) as mock:
            self.assertTrue(inspect.iscoroutinefunction(client.responses.create))
            value = await client.responses.create(**REQUEST)
            self.assertEqual(value["reasoning"], {"effort": "low"})
            mock.assert_called_once_with("demo-model")
            chat = client.chat.completions
            self.assertIs(await chat.create(**CHAT, stream=True), chat.stream)
            self.assertEqual(chat.calls, [{**CHAT, "stream": True, "reasoning_effort": "low"}])
        uninstrument(client)
        self.assertEqual(await client.responses.create(**REQUEST), REQUEST)
