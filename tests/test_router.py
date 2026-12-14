import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from effortpilot import Router


ROUTINE = "写一个 Python 函数给列表去重"
CRITICAL = "修复支付系统重复扣款"


class RouterTests(unittest.TestCase):
    def test_price_and_difficulty_interact(self):
        router = Router()
        for task, ratio, expected in [
            ("翻译成英文：早安", 0, "low"),
            (ROUTINE, 0, "high"), (ROUTINE, 1, "medium"), (ROUTINE, 4, "low"),
            ("Diagnose a deadlock", 1, "high"),
            (CRITICAL, 1, "xhigh"), (CRITICAL, 1000, "high"),
        ]:
            with self.subTest(task=task, ratio=ratio):
                decision = router.decide(task, multiplier=ratio)
                self.assertEqual(decision.effort, expected)
                self.assertIn(expected, decision.levels)
                self.assertFalse(decision.warnings)
                self.assertEqual(decision.to_dict()["patch"]["chat"], {"reasoning_effort": expected})

    def test_unknown_model_and_missing_price(self):
        decision = Router().decide(ROUTINE, "demo-model-other")
        self.assertIsNone(decision.effort)
        self.assertEqual(decision.multiplier, 1)
        self.assertEqual(decision.adjusted_score, decision.score)
        self.assertEqual(len(decision.warnings), 2)
        self.assertEqual(decision.to_dict()["patch"], {"responses": {}, "chat": {}})

    def test_custom_profiles_and_per_call_overrides(self):
        router = Router(default_levels=["medium"], models={
            "custom": {"levels": ["xhigh", "low", "low"], "multiplier": 8},
            "disabled": {"levels": []},
        })
        decision = router.decide(CRITICAL, "custom")
        self.assertEqual(decision.levels, ("low", "xhigh"))
        self.assertEqual(decision.effort, "xhigh")
        self.assertEqual(router.decide(CRITICAL, "custom", levels=["high"]).effort, "high")
        self.assertEqual(router.decide(CRITICAL, "another").effort, "medium")
        self.assertIsNone(router.decide(CRITICAL, "disabled").effort)

    def test_relative_config_and_price_precedence(self):
        with TemporaryDirectory() as folder:
            base = Path(folder)
            sheet = base / "prices.json"
            sheet.write_text('{"custom": 2, "demo-model": 4}', encoding="utf-8")
            (base / "catalog.json").write_text(
                '{"models":[{"slug":"custom","supported_reasoning_levels":[{"effort":"low"}]}]}',
                encoding="utf-8",
            )
            config = base / "router.toml"
            config.write_text(
                'catalog="catalog.json"\npricing_source="prices.json"\ncache_seconds=0\n'
                '[models.demo-model]\nmultiplier=0.25\nlevels=["medium"]',
                encoding="utf-8-sig",
            )
            router = Router.from_toml(config)
            custom = router.decide(ROUTINE, "custom")
            self.assertEqual((custom.multiplier, custom.effort), (2, "low"))
            self.assertEqual(router.decide(ROUTINE).multiplier, 0.25)
            self.assertEqual(router.decide(ROUTINE, multiplier=0).multiplier, 0)
            self.assertEqual(router.decide(CRITICAL).levels, ("medium",))
            self.assertTrue(router.decide(ROUTINE, "o3").warnings)
            sheet.write_text("invalid", encoding="utf-8")
            fallback = router.decide(ROUTINE, "custom")
            self.assertTrue(fallback.warnings)
            self.assertEqual(fallback.multiplier, 1)

    def test_route_preserves_explicit_effort_and_input(self):
        router = Router()
        for api, request, expected in [
            ("responses", {"input": ROUTINE, "reasoning": {"effort": "low", "summary": "auto"}},
             {"reasoning": {"effort": "medium", "summary": "auto"}}),
            ("chat", {"messages": [{"role": "user", "content": ROUTINE}], "reasoning_effort": None},
             {"reasoning_effort": "medium"}),
        ]:
            body = {"model": "demo-model", "stream": True, **request}
            original = deepcopy(body)
            self.assertEqual(router.route(body, api), (original, None))
            updated, decision = router.route(body, api, override=True, multiplier=1)
            self.assertEqual(updated, {**original, **expected})
            self.assertEqual(decision.effort, "medium")
            self.assertEqual(body, original)

    def test_pass_through(self):
        router = Router()
        for request in ({"model": "demo-model"}, {"input": ROUTINE}):
            self.assertEqual(router.route(request, "responses"), (request, None))
        plain = {"model": "demo-model", "input": ROUTINE}
        updated, _ = router.route(plain, "responses", multiplier=1)
        self.assertEqual(updated, {**plain, "reasoning": {"effort": "medium"}})
        unknown = {**plain, "model": "unlisted"}
        self.assertEqual(router.route(unknown, "responses")[0], unknown)
        body = {"model": "demo-model", "input": ROUTINE,
                "reasoning": {"experimental": {"persistent": {}}}}
        automatic = {**body, "reasoning": {**body["reasoning"], "effort": "auto"}}
        self.assertEqual(router.route(automatic, "responses", override=True), (body, None))

    def test_invalid_options(self):
        for options in ({"default_levels": ["typo"]}, {"cache_seconds": True},
                        {"models": {"custom": {"price": 1}}}):
            with self.assertRaises(ValueError):
                Router(**options)
        for ratio in (True, -1, float("inf"), float("nan"), "1"):
            with self.assertRaises(ValueError):
                Router().decide(ROUTINE, multiplier=ratio)
