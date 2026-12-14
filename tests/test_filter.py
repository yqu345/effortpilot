import ast
import importlib.util
import json
import sys
import unittest
from unittest.mock import patch

from tools.build_filter import OUTPUT, render


class BundleTests(unittest.TestCase):
    def test_single_file_is_current(self):
        source = OUTPUT.read_text(encoding="utf-8")
        self.assertEqual(source, render(), "Run python tools/build_filter.py")
        tree = ast.parse(source)
        self.assertTrue(ast.get_docstring(tree).startswith("title: EffortPilot"))
        allowed = sys.stdlib_module_names | {"pydantic"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for name in node.names:
                    self.assertIn(name.name.split(".")[0], allowed)
            if isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                self.assertIn(node.module.split(".")[0], allowed)


@unittest.skipUnless(importlib.util.find_spec("pydantic"), "Requires Open WebUI's Pydantic")
class FilterTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        # Load one standalone file, as an Open WebUI Function would be loaded.
        spec = importlib.util.spec_from_file_location("function_effortpilot", OUTPUT)
        cls.plugin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.plugin)

    def setUp(self):
        self.plugin._router.cache_clear()
        self.filter = self.plugin.Filter()
        self.body = {"model": "demo-model", "stream": True, "messages": [
            {"role": "system", "content": "Design a distributed system"},
            {"role": "user", "content": "写一个 Python 函数处理 CSV"},
        ]}

    async def test_offline_by_default_and_preserves_explicit_effort(self):
        with patch.object(self.plugin, "_read", side_effect=AssertionError("unexpected pricing")):
            result = await self.filter.inlet(self.body)
            self.assertEqual(result, {**self.body, "reasoning_effort": "medium"})
            self.assertNotIn("reasoning_effort", self.body)
            explicit = {**self.body, "reasoning_effort": "high"}
            self.assertEqual(await self.filter.inlet(explicit), explicit)
            self.filter.valves.override_explicit = True
            self.assertEqual(await self.filter.inlet(explicit), result)

    async def test_unknown_models_and_live_valve_changes(self):
        data = {**self.body, "model": "custom"}
        self.assertEqual(await self.filter.inlet(data), data)
        self.filter.valves.default_levels = "low, medium, high"
        result = await self.filter.inlet(data)
        self.assertEqual(result["reasoning_effort"], "medium")
        self.filter.valves.models_json = json.dumps({
            "custom": {"levels": ["low", "high"], "multiplier": 0.25}
        })
        result = await self.filter.inlet(data)
        self.assertEqual(result["reasoning_effort"], "high")

    async def test_price_lookup_receives_only_configured_source_and_reuses_cache(self):
        source = "https://pricing.invalid/api/pricing"
        self.filter.valves.pricing_source = source
        sheet = b'{"data":[{"model_name":"demo-model","quota_type":0,"model_ratio":4}]}'
        with patch.object(self.plugin, "_read", return_value=sheet) as read:
            for _ in range(2):
                result = await self.filter.inlet({**self.body, "reasoning_effort": "auto"})
                self.assertEqual(result["reasoning_effort"], "low")
            read.assert_called_once_with(source)

    async def test_bad_settings_leave_chat_untouched(self):
        self.filter.valves.models_json = "{"
        with self.assertWarnsRegex(RuntimeWarning, "EffortPilot"):
            self.assertEqual(await self.filter.inlet(self.body), self.body)
