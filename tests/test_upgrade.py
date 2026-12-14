"""Synthetic installation only. Never launch, probe or modify a live service."""

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import call, patch

from effortpilot import codex


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(TemporaryDirectory(prefix="测试 升级 ")))
        self.root = home / "EffortPilot"
        self.package = self.root / "effortpilot"
        self.package.mkdir(parents=True)
        (self.package / "old.py").write_bytes(b"# original runtime")
        self.existing = {
            home / "config.toml": b'model_provider="a"\n[model_providers.a]\nbase_url="http://127.0.0.1:18765/v1"',
            self.root / "config-test.toml.bak": b"# original config",
            self.root / "effortpilot.toml": b"cache_seconds=42",
            self.root / "run.py": b"# original launcher",
            home / "pythonw.exe": b"stub",
            home / "Microsoft/Windows/Start Menu/Programs/Startup" / codex.LINK: b"shortcut",
        }
        for file, data in self.existing.items():
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(data)
        self.old = dict(instance="previous", port=18765, provider="a",
                        local="http://127.0.0.1:18765/v1", upstream="https://example.invalid/v1",
                        python=str(home / "pythonw.exe"), config=str(home / "config.toml"),
                        backup=str(self.root / "config-test.toml.bak"), custom="preserve")
        self.state_file = self.root / codex.STATE
        self.raw = json.dumps(self.old, indent=2).encode()
        self.state_file.write_bytes(self.raw)
        self.enterContext(patch.object(Path, "home", return_value=home))
        env = {"LOCALAPPDATA": str(home), "APPDATA": str(home)}
        self.enterContext(patch.object(codex, "os", SimpleNamespace(name="nt", environ=env)))
        self.launch = self.enterContext(patch.object(codex, "_launch"))
        self.healthy = self.enterContext(patch.object(codex, "_healthy", return_value=True))
        self.available = self.enterContext(patch.object(codex, "_available", return_value=True))
        self.live = self.enterContext(patch.object(codex, "_local_json", return_value=None))
        self.clock = self.enterContext(patch.object(codex, "time"))
        self.clock.monotonic.return_value = 0

    def assert_preserved(self):
        for path, data in self.existing.items():
            self.assertEqual(path.read_bytes(), data)
        self.assertEqual(list(self.root.glob(".upgrade-*")), [])

    def assert_restored(self):
        self.assert_preserved()
        self.assertEqual(self.state_file.read_bytes(), self.raw)
        self.assertEqual([p.name for p in self.package.iterdir()], ["old.py"])
        self.assertEqual((self.package / "old.py").read_bytes(), b"# original runtime")

    def test_refreshes_packaged_code_and_rotates_before_waiting(self):
        def check_rotated(port):
            self.assertEqual(port, self.old["port"])
            self.assertNotEqual(codex._read_state(self.root)["instance"], self.old["instance"])
            self.assertTrue((self.package / "old.py").is_file())
            return self.available.call_count > 1

        self.available.side_effect = check_rotated
        state = codex.upgrade(self.root)
        self.assert_preserved()
        self.assertEqual(state, {**self.old, "instance": state["instance"]})
        self.assertEqual(codex._read_state(self.root), state)
        self.launch.assert_called_once_with(self.root, state)
        self.healthy.assert_has_calls([call(self.old), call(state)])
        self.clock.sleep.assert_called_once()
        self.assertFalse((self.package / "old.py").exists())
        for file in Path(codex.__file__).parent.iterdir():
            if file.suffix in (".py", ".html"):
                self.assertEqual((self.package / file.name).read_bytes(), file.read_bytes())

    def test_failed_launch_restores_previous_runtime_and_restarts_it(self):
        self.healthy.side_effect = [True, False]
        self.launch.side_effect = [ValueError("startup failed"), None]
        with self.assertRaisesRegex(ValueError, "恢复"):
            codex.upgrade(self.root)
        self.assert_restored()
        self.assertEqual(self.launch.call_count, 2)
        self.launch.assert_called_with(self.root, self.old)

    def test_bad_health_after_launch_rolls_back(self):
        self.healthy.side_effect = [True, False, False]
        with self.assertRaisesRegex(ValueError, "恢复"):
            codex.upgrade(self.root)
        self.assert_restored()
        self.launch.assert_called_with(self.root, self.old)

    def test_port_release_timeout_reverts_state_without_terminating_listener(self):
        self.available.return_value = False
        self.clock.monotonic.side_effect = [0, 2, 6]
        with self.assertRaisesRegex(ValueError, "超时"):
            codex.upgrade(self.root)
        self.assert_restored()
        self.launch.assert_not_called()

    def test_unrelated_listener_is_left_alone(self):
        self.healthy.return_value = False
        self.available.return_value = False
        with self.assertRaisesRegex(ValueError, "端口"):
            codex.upgrade(self.root)
        self.assert_restored()
        self.launch.assert_not_called()

    def test_failed_staging_does_not_stop_old_service(self):
        with patch.object(codex, "_copy_package", side_effect=OSError("no space")):
            with self.assertRaises(OSError):
                codex.upgrade(self.root)
        self.assert_restored()
        self.healthy.assert_not_called()
        self.launch.assert_not_called()

    def test_manage_upgrade_and_optional_live_status(self):
        with patch.object(codex, "upgrade") as upgrade, redirect_stdout(io.StringIO()):
            codex.manage(SimpleNamespace(action="upgrade"))
            upgrade.assert_called_once_with(self.root)
        for live in (None, {"latest": {"effort": "high"}}, {"instance": "stranger"}):
            self.live.return_value = live
            with redirect_stdout(io.StringIO()) as output:
                codex.manage(SimpleNamespace(action="status"))
            info = json.loads(output.getvalue())
            self.assertTrue(info["running"] and info["connected"] and info["startup"])
            self.assertEqual(info["port"], self.old["port"])
            self.assertEqual(info["backup"], self.old["backup"])
            self.live.assert_called_with(self.old, "/status")
            if live and "latest" in live:
                self.assertEqual(info["live"], live)
            else:
                self.assertNotIn("live", info)
