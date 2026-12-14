"""Test reversible integration with synthetic configs and no real startup or network."""

import json
import tomllib
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from effortpilot import codex


UPSTREAM = "https://example.invalid/service/v1"
PORT = 18765
LOCAL = f"http://127.0.0.1:{PORT}/v1"
CONFIG = f'''# 保留中文、注释、换行和其他提供商
model_provider = "test.custom"
model = "demo-model"
model_catalog_json = "catalog.json"

[model_providers.other]
base_url = "{UPSTREAM}"

[model_providers."test.custom"] # selected
wire_api = "responses"
  base_url  =  "{UPSTREAM}"  # endpoint
name = 'Test'
'''.replace("\n", "\r\n").encode("utf-8-sig")


class CodexTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory(prefix="EffortPilot 测试 ")))
        self.root = self.home / "integration"
        self.config = self.home / "config.toml"
        self.config.write_bytes(CONFIG)
        self.link = self.home / codex.LINK
        self.exe = self.home / "pythonw.exe"
        self.exe.touch()
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.object(codex, "sys", executable=str(self.home / "python.exe")))
        self.launch = self.enterContext(patch.object(codex, "_launch"))
        self.healthy = self.enterContext(patch.object(codex, "_healthy", return_value=True))
        self.startup = self.enterContext(patch.object(
            codex, "_startup_link", side_effect=lambda link, exe, root: link.touch()
        ))

    def install(self, port=PORT, pricing=None):
        return codex.install(self.root, self.link, self.config, port, pricing)

    def assert_disconnected(self, expected=CONFIG):
        self.assertEqual(self.config.read_bytes(), expected)
        self.assertFalse(self.link.exists())
        self.assertFalse((self.root / codex.STATE).exists())

    def test_only_active_url_changes_and_original_bytes_round_trip(self):
        raw = CONFIG.replace(f'"{UPSTREAM}"  #'.encode(), f"'{UPSTREAM}'  #".encode())
        self.config.write_bytes(raw)
        state = self.install()
        self.assertEqual(state["upstream"], UPSTREAM)
        self.assertEqual(state["local"], LOCAL)
        self.launch.assert_called_once_with(self.root, state)
        self.startup.assert_called_once_with(self.link, self.exe, self.root)
        self.assertEqual(Path(state["backup"]).read_bytes(), raw)
        expected = CONFIG.replace(f'"{UPSTREAM}"  #'.encode(), f'"{LOCAL}"  #'.encode())
        self.assertEqual(self.config.read_bytes(), expected)
        self.assertTrue((self.root / "run.py").is_file())
        self.assertTrue((self.root / "effortpilot" / "playground.html").is_file())
        codex.uninstall(self.root, self.link)
        self.assert_disconnected(raw)
        self.assertEqual(Path(state["backup"]).read_bytes(), raw)

    def test_uninstall_preserves_formatting_and_semantic_edits(self):
        for edit in (b"# new comment\r\n", b"extra_setting = 5\r\n"):
            with self.subTest(edit=edit):
                self.config.write_bytes(CONFIG)
                self.install()
                self.config.write_bytes(self.config.read_bytes() + edit)
                codex.uninstall(self.root, self.link)
                self.assert_disconnected(CONFIG + edit)

    def test_changed_upstream_is_never_overwritten(self):
        self.install()
        changed = self.config.read_bytes().replace(LOCAL.encode(), b"https://new.invalid/v1")
        self.config.write_bytes(changed)
        codex.uninstall(self.root, self.link)
        self.assert_disconnected(changed)

    def test_uninstall_refuses_to_disconnect_another_provider(self):
        self.install()
        installed = self.config.read_bytes()
        shared = installed.replace(UPSTREAM.encode(), LOCAL.encode())
        self.config.write_bytes(shared)
        with self.assertRaises(ValueError):
            codex.uninstall(self.root, self.link)
        self.assertEqual(self.config.read_bytes(), shared)
        self.assertTrue((self.root / codex.STATE).is_file())
        self.assertTrue(self.link.is_file())
        comment = f"# formerly used {LOCAL}\r\n".encode()
        self.config.write_bytes(installed + comment)
        codex.uninstall(self.root, self.link)
        self.assert_disconnected(CONFIG + comment)

    def test_install_detects_catalog_and_local_pricing(self):
        catalog = self.home / "catalog.json"
        catalog.write_text(json.dumps({"models": []}), encoding="utf-8")
        db = self.home / ".cc-switch" / "cc-switch.db"
        db.parent.mkdir()
        db.touch()
        self.install()
        settings = tomllib.loads((self.root / "effortpilot.toml").read_text(encoding="utf-8"))
        self.assertEqual(Path(settings["catalog"]), catalog)
        self.assertEqual(settings["pricing_source"], "ccswitch://2")

    def test_unsupported_config_is_untouched(self):
        for raw in (
            b"model = 'demo-model'",
            b'model_provider = "x"\nmodel_providers.x = 42',
            b'model_provider = "x"\nmodel_providers.x.base_url = 42',
            CONFIG.replace(b'"responses"', b'"chat"'),
            CONFIG + b"supports_websockets = true",
            CONFIG + b'query_params = { api = "test" }',
            CONFIG.replace(UPSTREAM.encode(), b"http://remote.invalid/v1"),
            CONFIG + b"not valid TOML",
        ):
            with self.subTest(raw=raw):
                self.config.write_bytes(raw)
                with self.assertRaises(ValueError):
                    self.install()
                self.assert_disconnected(raw)
        self.launch.assert_not_called()
        self.startup.assert_not_called()

    def test_rejects_invalid_ports_and_missing_pythonw(self):
        for port in (0, 1023, 65536):
            with self.subTest(port=port), self.assertRaises(ValueError):
                self.install(port=port)
        self.exe.unlink()
        with self.assertRaises(ValueError):
            self.install()
        self.assert_disconnected()
        self.launch.assert_not_called()

    def test_duplicate_install_does_not_replace_existing_state_or_link(self):
        self.link.write_bytes(b"unrelated")
        with self.assertRaises(ValueError):
            self.install()
        self.assertEqual(self.link.read_bytes(), b"unrelated")
        self.link.unlink()
        self.install()
        state = self.root / codex.STATE
        saved = state.read_bytes()
        installed = self.config.read_bytes()
        with self.assertRaises(ValueError):
            self.install(port=PORT + 1)
        self.assertEqual(state.read_bytes(), saved)
        self.assertEqual(self.config.read_bytes(), installed)
        self.launch.assert_called_once()
        self.startup.assert_called_once()

    def test_failed_health_check_removes_startup_and_state(self):
        self.healthy.return_value = False
        with self.assertRaises(ValueError):
            self.install()
        self.assert_disconnected()

    def test_concurrent_config_change_aborts_install_without_overwriting_it(self):
        changed = CONFIG + b"# editor saved during install\r\n"
        self.launch.side_effect = lambda *args: self.config.write_bytes(changed)
        with self.assertRaises(ValueError):
            self.install()
        self.assert_disconnected(changed)
