"""Priority rules using only synthetic models and responses."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from effortpilot import Router, codex
from effortpilot.live import Live
from effortpilot.meter import Observation
from effortpilot.native import CATALOG, RECORD, sync_catalog


class PriorityTests(unittest.TestCase):
    def setUp(self):
        model = {"levels": ["low", "medium", "high", "xhigh", "max", "ultra"],
                 "multiplier": 4, "preferred_effort": "medium"}
        self.router = Router(models={"test": model})
        self.live = Live(self.router, "https://example.invalid/v1", model="test")
        self.scope = self.live.scope()
        self.live.presets = ("ultra", "max")
        ticket = self.live.begin(self.scope, "responses", "test", "ultra")
        self.live.finish(ticket, Observation(model="test", completed=True, effort="medium"), 200)

    def select(self, task, client="max"):
        body = {"model": "test", "input": task, "reasoning": {"effort": client}}
        updated, decision, ticket = self.live.route(body, "responses", True, self.scope)
        self.assertEqual(updated["reasoning"]["effort"], ticket.requested)
        self.live.finish(ticket, Observation(completed=True, effort=ticket.requested), 200)
        return decision

    def test_request_client_profile_and_auto(self):
        self.assertEqual(self.select("翻译成英文：早安").effort, "medium")
        self.assertEqual(self.select("翻译成英文：早安", "high").effort, "high")
        self.assertEqual(self.select("用 xhigh 思考，翻译成英文：早安", "high").effort, "xhigh")
        self.assertEqual(self.select("[effort=auto] 翻译成英文：早安", "high").effort, "low")
        self.assertEqual(self.select("[effort=low] 修复支付系统重复扣款", "high").effort, "low")

    def test_user_preference_and_reported_limits(self):
        decision = self.select("[effort=ultra] 解决问题")
        self.assertEqual(decision.preferred, "ultra")
        self.assertEqual(decision.effort, "max")
        self.assertTrue(decision.warnings)
        self.assertEqual(self.live.status()["preferred"], "ultra")
        self.assertEqual(self.live.status()["reported"], "max")
        self.assertEqual(self.select("请用最高档推理，检查这个方案").effort, "max")
        self.assertEqual(self.select("请用最低档，处理数据").effort, "low")

    def test_no_override_keeps_explicit_request(self):
        body = {"model": "test", "input": "[effort=low] hi", "reasoning": {"effort": "high"}}
        self.assertEqual(self.router.route(body, "responses"), (body, None))

    def test_unknown_model_and_disabled_profile(self):
        router = Router(models={"new": {"preferred_effort": "high"},
                                "skip": {"levels": [], "preferred_effort": "high"}})
        self.assertEqual(router.decide("hi", "new").effort, "high")
        self.assertIsNone(router.decide("hi", "skip").effort)
        self.assertIsNone(router.decide("[effort=high] hello", "unknown").effort)
        with self.assertRaises(ValueError):
            Router(models={"model": {"preferred_effort": "extreme"}})

    def test_model_change_does_not_apply_codex_preset_rules(self):
        body = {"model": "demo-model", "input": "hello", "reasoning": {"effort": "high"}}
        result, _, _ = self.live.route(body, "responses", True, self.scope)
        self.assertEqual(result["reasoning"]["effort"], "low")

    def test_full_uninstall_after_filtering_preserves_edits_and_original_catalog(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        config = root / "config.toml"
        backup = root / "original.toml"
        catalog = root / "catalog.json"
        link = root / "test.lnk"
        link.touch()
        levels = [{"effort": x} for x in self.router.profiles["test"]]
        source = json.dumps({"models": [dict(slug="test", display_name="Model",
                            supported_reasoning_levels=levels, default_reasoning_level="ultra")]}).encode()
        catalog.write_bytes(source)
        url, local = "https://example.invalid/v1", "http://127.0.0.1:18765/v1"
        raw = ('model = "test"\nmodel_reasoning_effort = "ultra"\nmodel_provider = "a"\n'
               'model_catalog_json = "catalog.json"\n[model_providers.a]\n'
               f'base_url = "{url}"\n').encode()
        backup.write_bytes(raw)
        config.write_bytes(codex.replace_url(raw, "a", url, local))
        state = dict(instance="test", local=local, upstream=url, provider="a",
                     config=str(config), backup=str(backup))
        (root / codex.STATE).write_text(json.dumps(state), encoding="utf-8")
        self.select("[effort=max] hello")
        self.assertTrue(sync_catalog(root, state, "test", self.live.status()))
        self.assertEqual(codex._parse(config.read_bytes())["model_reasoning_effort"], "max")
        edit = b"# an unrelated change\n"
        config.write_bytes(config.read_bytes() + edit)
        codex.uninstall(root, link)
        self.assertEqual(config.read_bytes(), raw + edit)
        self.assertEqual(catalog.read_bytes(), source)
        self.assertEqual(backup.read_bytes(), raw)
        for item in (link, root / CATALOG, root / RECORD, root / codex.STATE):
            self.assertFalse(item.exists())

    def test_cc_switch_port_must_match_for_diagnostics(self):
        import sqlite3
        from contextlib import closing
        home = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(Path, "home", return_value=home))
        folder = home / ".cc-switch"
        folder.mkdir()
        with closing(sqlite3.connect(folder / "cc-switch.db")) as db:
            db.executescript("CREATE TABLE proxy_config (app_type, listen_port);"
                             "INSERT INTO proxy_config VALUES ('codex', 12345);")
        self.assertEqual(codex._cc_directory("http://127.0.0.1:12345/v1"), folder)
        self.assertIsNone(codex._cc_directory("http://127.0.0.1:12346/v1"))
        self.assertIsNone(codex._cc_directory("https://example.invalid/v1"))
