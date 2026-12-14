"""Only synthetic installations. No live Codex data, processes or requests."""

import json
import tomllib
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from effortpilot import codex
from effortpilot.native import CATALOG, RECORD, restore_settings, sync_catalog


class NativeTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(TemporaryDirectory(prefix="目录测试 ")))
        self.root = home / "runtime"
        self.root.mkdir()
        self.managed = self.root / CATALOG
        self.record = self.root / RECORD
        self.source = home / "models.json"
        self.config = home / "config.toml"
        self.backup = self.root / "config-test.toml.bak"
        self.row = dict(slug="test", display_name="Demo", default_reasoning_level="ultra",
                        supported_reasoning_levels=[{"effort": k} for k in ("low", "medium", "high", "ultra")])
        self.models = {"models": [self.row, {**self.row, "slug": "other"}]}
        self.original = json.dumps(self.models).encode()
        self.source.write_bytes(self.original)
        self.raw = (
            "model = 'test'\r\nmodel_provider = 'a'\r\n"
            "model_catalog_json = 'models.json' # 保留\r\n"
            'model_reasoning_effort = "ultra"  # default\r\n'
            "[model_providers.a]\r\n"
            "base_url = 'http://127.0.0.1:18765/v1'\r\n"
            "name = 'private, omit from restore record'\r\n"
        ).encode("utf-8-sig")
        self.write_initial(self.raw)
        self.state = dict(config=str(self.config), backup=str(self.backup), provider="a",
                          local="http://127.0.0.1:18765/v1", instance="one")
        (self.root / codex.STATE).write_text(json.dumps(self.state), encoding="utf-8")
        self.report = dict(levels=["low", "medium", "high"], verified_levels=["high", "medium", "low"],
                           rejected=[], remapped={"ultra": "medium"})

    def write_initial(self, raw):
        self.config.write_bytes(raw)
        self.backup.write_bytes(raw.replace(b":18765/", b":13200/"))

    def sync(self, **report):
        return sync_catalog(self.root, self.state, "test", {**self.report, **report})

    def settings(self):
        return tomllib.loads(self.config.read_text(encoding="utf-8-sig"))

    def test_generated_copy_is_reversible_without_touching_other_models(self):
        self.assertTrue(self.sync())
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertEqual(self.settings()["model_catalog_json"], str(self.managed.resolve()))
        self.assertEqual(self.settings()["model_reasoning_effort"], "high")
        models = json.loads(self.managed.read_bytes())["models"]
        self.assertEqual(models[1], self.models["models"][1])
        self.assertEqual(models[0]["display_name"], "Demo · 自动（已验证 3 档）")
        self.assertEqual(models[0]["default_reasoning_level"], "high")
        self.assertEqual(models[0]["supported_reasoning_levels"], self.row["supported_reasoning_levels"][:-1])
        self.assertNotIn(b"private", self.record.read_bytes())
        modified = self.config.read_bytes()
        self.assertEqual(restore_settings(self.root, modified), self.raw)
        self.assertEqual(self.config.read_bytes(), modified)
        with patch.object(codex, "_save") as save:
            self.assertTrue(self.sync())
            save.assert_not_called()

    def test_evidence_can_restrict_and_later_restore_levels_from_original(self):
        self.assertTrue(self.sync(verified_levels=["medium"], rejected=["high"]))
        self.assertEqual(self.settings()["model_reasoning_effort"], "medium")
        first = json.loads(self.managed.read_bytes())["models"][0]
        self.assertEqual(first["display_name"], "Demo · 自动")
        self.assertEqual(len(first["supported_reasoning_levels"]), 2)
        self.assertTrue(self.sync())
        self.assertEqual(self.settings()["model_reasoning_effort"], "high")
        self.assertTrue(self.sync(levels=["low", "medium", "high", "ultra"], remapped={}))
        self.assertEqual(self.settings()["model_reasoning_effort"], "ultra")
        self.assertEqual(len(json.loads(self.managed.read_bytes())["models"][0]["supported_reasoning_levels"]), 4)
        self.assertEqual(restore_settings(self.root, self.config.read_bytes()), self.raw)

    def test_remapped_default_with_no_direct_verification(self):
        self.assertTrue(self.sync(verified_levels=[]))
        self.assertEqual(self.settings()["model_reasoning_effort"], "medium")
        self.assertEqual(json.loads(self.managed.read_bytes())["models"][0]["display_name"], "Demo · 自动")

    def test_absent_default_is_not_invented(self):
        raw = self.raw.replace(b'model_reasoning_effort = "ultra"  # default\r\n', b"")
        self.write_initial(raw)
        self.assertTrue(self.sync())
        self.assertNotIn("model_reasoning_effort", self.settings())
        self.assertEqual(restore_settings(self.root, self.config.read_bytes()), raw)

    def test_later_user_settings_survive_sync_and_restore(self):
        self.assertTrue(self.sync())
        addition = b"# user note\r\n"
        edited = self.config.read_bytes().replace(b'"high"', b'"low"') + addition
        self.config.write_bytes(edited)
        self.assertFalse(self.sync())
        self.assertEqual(self.config.read_bytes(), edited)
        expected = self.raw.replace(b'"ultra"', b'"low"') + addition
        self.assertEqual(restore_settings(self.root, edited), expected)
        other = edited.replace(str(self.managed.resolve()).encode(), b"manual.json")
        self.config.write_bytes(other)
        self.assertFalse(self.sync())
        self.assertEqual(restore_settings(self.root, other), other)

    def test_unrelated_edits_are_preserved_while_resyncing(self):
        self.assertTrue(self.sync())
        extra = b"# user note\r\n"
        self.config.write_bytes(self.config.read_bytes() + extra)
        self.assertTrue(self.sync(verified_levels=["medium"]))
        self.assertEqual(restore_settings(self.root, self.config.read_bytes()), self.raw + extra)

    def test_inactive_stale_or_edited_installation_is_skipped(self):
        for raw in (self.raw.replace(b":18765/", b":1234/"),
                    self.raw.replace(b"'test'", b"'other'"),
                    self.raw.replace(b'"ultra"', b'"low"')):
            self.config.write_bytes(raw)
            self.assertFalse(self.sync())
            self.assertEqual(self.config.read_bytes(), raw)
        self.config.write_bytes(self.raw)
        self.state["instance"] = "wrong"
        self.assertFalse(self.sync())
        self.assertFalse(self.managed.exists())
        self.assertFalse(self.record.exists())

    def test_empty_evidence_and_invalid_or_edited_files_do_not_clobber_settings(self):
        self.assertFalse(self.sync(levels=[]))
        self.source.write_bytes(b"not JSON")
        self.assertFalse(self.sync())
        self.assertEqual(self.config.read_bytes(), self.raw)
        self.source.write_bytes(self.original)
        self.assertTrue(self.sync())
        self.managed.write_bytes(b"my edit")
        self.assertFalse(self.sync())
        self.assertEqual(self.managed.read_bytes(), b"my edit")
        self.record.write_bytes(b"bad")
        with self.assertRaises(ValueError):
            restore_settings(self.root, self.config.read_bytes())

    def test_concurrent_toml_edit_rolls_back_generated_files_only(self):
        original_save = codex._save
        edit = self.raw + b"# user edit\r\n"

        def concurrent(path, data, before=None):
            if path == self.config:
                self.config.write_bytes(edit)
            original_save(path, data, before)

        with patch.object(codex, "_save", side_effect=concurrent):
            self.assertFalse(self.sync())
        self.assertEqual(self.config.read_bytes(), edit)
        self.assertFalse(self.record.exists())
        self.assertFalse(self.managed.exists())
