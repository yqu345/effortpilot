"""CC Switch rewrites simulated using synthetic files and controlled timestamps."""

import json
import os
import time
import tomllib
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from effortpilot import codex, native


class ReconnectTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory(prefix="重连 测试 "))).resolve()
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("unexpected network")))
        self.root = self.home / "runtime"
        self.root.mkdir()
        self.config = self.home / "config.toml"
        self.source = self.home / "cc-switch-model-catalog.json"
        self.managed = self.root / native.CATALOG
        self.backup = self.root / "config-original.toml.bak"
        self.state = dict(instance="test", model="demo", provider="custom", port=18765,
                          config=str(self.config), backup=str(self.backup),
                          upstream="http://127.0.0.1:15721/v1", local="http://127.0.0.1:18765/v1")
        (self.root / codex.STATE).write_text(json.dumps(self.state), encoding="utf-8")
        self.report = dict(levels=["low", "medium", "high"], verified_levels=["low", "medium", "high"],
                           rejected=[], remapped={"ultra": "medium"})
        self.initial = (
            'model = "demo"\r\nmodel_provider = "custom"\r\n'
            f"model_catalog_json = '{self.source}' # 路径\r\n"
            'model_reasoning_effort = "ultra" # 预设\r\n'
            'theme = "old"\r\n[model_providers.custom]\r\n'
            f'base_url = "{self.state["upstream"]}" # active\r\n'
            'wire_api = "responses"\r\n'
        ).encode("utf-8")
        self.backup.write_bytes(self.initial)
        self.config.write_bytes(codex.replace_url(self.initial, "custom", self.state["upstream"],
                                                  self.state["local"]))
        row = dict(slug="demo", display_name="Old", default_reasoning_level="ultra",
                   supported_reasoning_levels=[{"effort": k} for k in ("low", "medium", "high", "ultra")])
        self.source.write_bytes(json.dumps({"models": [row]}).encode())
        self.assertTrue(native.sync_catalog(self.root, self.state, "demo", self.report))

        # Simulate CC Switch replacing both files, including a new default and unrelated edits.
        self.latest = (self.initial.replace(b'"ultra"', b'"high"').replace(b'"old"', b'"new"')
                       + b'request_max_retries = 2 # custom edit\r\n')
        self.new_catalog = json.dumps({"models": [dict(row, display_name="Updated",
                                                       default_reasoning_level="high")]}).encode()
        self.source.write_bytes(self.new_catalog)
        self.config.write_bytes(self.latest)
        self.now = time.time() - 1
        self.timestamp(self.managed, -12)
        self.timestamp(self.source, -0.5)
        self.timestamp(self.config, 0)

    def timestamp(self, path, offset):
        stamp = self.now + offset
        os.utime(path, (stamp, stamp))

    def reconnect(self):
        return native.reconnect_cc(self.root, self.state, "demo", self.report)

    def assert_skipped(self):
        def snapshot():
            return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.home.rglob("*") if p.is_file()}

        before = snapshot()
        self.assertFalse(self.reconnect())
        self.assertEqual(snapshot(), before)

    def test_reconnect_restores_latest_preset_and_unrelated_changes_on_uninstall(self):
        self.assertTrue(self.reconnect())
        current = self.config.read_bytes()
        self.assertEqual(codex.provider(current), ("custom", self.state["local"]))
        settings = tomllib.loads(current.decode())
        self.assertEqual(Path(settings["model_catalog_json"]), self.managed)
        self.assertEqual(settings["model_reasoning_effort"], "high")
        self.assertEqual(settings["theme"], "new")
        row = json.loads(self.managed.read_bytes())["models"][0]
        self.assertIn("Updated · 自动", row["display_name"])
        self.assertEqual([level["effort"] for level in row["supported_reasoning_levels"]],
                         self.report["levels"])
        self.assertEqual(self.source.read_bytes(), self.new_catalog)
        self.assertEqual(self.backup.read_bytes(), self.initial)
        restored = native.restore_settings(self.root, current)
        restored = codex.replace_url(restored, "custom", self.state["local"], self.state["upstream"])
        self.assertEqual(restored, self.latest)

    def test_reconnect_skips_changed_upstream_model_or_provider(self):
        for before, after in ((b":15721/", b":15722/"), (b'"demo"', b'"different"'),
                              (b"custom", b"other")):
            with self.subTest(change=after):
                self.config.write_bytes(self.latest.replace(before, after))
                self.timestamp(self.config, 0)
                self.assert_skipped()

    def test_reconnect_skips_another_directory_even_with_identical_catalog_filename(self):
        alternate = self.home / "other" / self.source.name
        alternate.parent.mkdir()
        alternate.write_bytes(self.new_catalog)
        self.timestamp(alternate, -0.5)
        self.config.write_bytes(self.latest.replace(str(self.source).encode(), str(alternate).encode()))
        self.timestamp(self.config, 0)
        self.assert_skipped()

    def test_reconnect_requires_synchronized_writes_newer_than_automatic_catalog(self):
        for source, config in ((-6, 0), (0, -6), (-12, -12), (-18, -17)):
            with self.subTest(source=source, config=config):
                self.timestamp(self.source, source)
                self.timestamp(self.config, config)
                self.assert_skipped()

    def test_reconnect_preserves_hand_edited_copy_even_with_older_timestamp(self):
        self.managed.write_bytes(self.managed.read_bytes() + b"\n ")
        self.timestamp(self.managed, -12)
        self.assert_skipped()
