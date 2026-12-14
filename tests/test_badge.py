import unittest
from unittest.mock import patch

from effortpilot import badge


class BadgeTests(unittest.TestCase):
    def test_ready_and_sending_do_not_reuse_old_charges(self):
        state = dict(phase="ready", verified=4, candidate_count=6, effort="high",
                     usd="2.00", cost_source="ccswitch", multiplier=0.5)
        self.assertEqual(badge._parts(state), ("自动", "已验证 4/6 档"))
        self.assertEqual(badge._parts({}), ("自动", "等待请求"))
        state.update(phase="sending", active=1)
        self.assertEqual(badge._parts(state), ("已选 high  0.5×", "请求中…"))
        state.update(active=2)
        self.assertEqual(badge._parts(state)[1], "2 个请求进行中")
        state.update(phase="failed")
        self.assertEqual(badge._parts(state), ("请求失败", "已选 high  0.5×"))

    def test_actual_and_selected_levels_are_distinct_from_cost_source(self):
        state = dict(phase="done", confirmed=True, effort="low", input_tokens=2100,
                     output_tokens=47, usd="0.013200", cost_source="estimate")
        self.assertEqual(badge._parts(state), ("回报 low", "2,147 Token", "估算 $0.0132"))
        self.assertEqual(badge._parts(dict(state, requested="high"))[0], "high → 回报 low")
        state.update(confirmed=False, cost_source="ccswitch", usd="0", multiplier=0)
        self.assertEqual(badge._parts(state), ("已选 low  0×", "2,147 Token", "CC Switch $0.00"))
        state.update(usd="0.00000001")
        self.assertEqual(badge._parts(state)[2], "CC Switch <$0.000001")

    def test_incomplete_usage_is_not_reported_as_zero_or_total(self):
        for amount in (None, "-1", "NaN", "infinity", "invalid"):
            state = dict(phase="done", input_tokens=43, usd=amount, cost_source="estimate")
            self.assertEqual(badge._parts(state), ("沿用默认", "Token 未知", "费用未知"))
        state.update(usd="0", cost_source="unknown", input_tokens=0, output_tokens=0)
        self.assertEqual(badge._parts(state)[1:], ("0 Token", "费用未知"))

    def test_matches_the_packaged_desktop_app_but_not_cli_or_chatgpt(self):
        package = r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1_x64__example\app"
        for name in ("ChatGPT.exe", "Codex.exe"):
            self.assertTrue(badge._is_codex(package + "\\" + name, "Chrome_WidgetWin_1"))
        self.assertFalse(badge._is_codex(package.replace("Codex", "ChatGPT") + r"\ChatGPT.exe",
                                         "Chrome_WidgetWin_1"))
        self.assertTrue(badge._is_codex(r"C:\Codex\Codex.exe", "Chrome_WidgetWin_1"))
        self.assertFalse(badge._is_codex(r"C:\bin\codex.exe", "ConsoleWindowClass"))
        self.assertFalse(badge._is_codex(r"C:\bin\other.exe", "Chrome_WidgetWin_1"))

    def test_scaled_geometry_supports_negative_monitor_coordinates(self):
        args = (-2000, 0, 2000, 1250, (600, 50), 192)
        self.assertEqual(badge._position(*args, (20, 400)), (-1300, 10))
        self.assertIsNone(badge._position(*args, (-1000, 24)))
        self.assertIsNone(badge._position(0, 0, 640, 480, (300, 25), 96, (0, 0)))
        self.assertIsNone(badge._position(0, 0, 1100, 240, (300, 25), 96, (0, 0)))

    def test_starts_only_one_daemon_and_no_ui_on_other_platforms(self):
        with patch.object(badge, "_worker", None), patch.object(badge.threading, "Thread") as thread:
            with patch.object(badge.sys, "platform", "linux"):
                badge.start_badge(dict)
                thread.assert_not_called()
            with patch.object(badge.sys, "platform", "win32"):
                badge.start_badge(dict)
                badge.start_badge(dict)
            thread.assert_called_once()
            self.assertTrue(thread.call_args.kwargs["daemon"])
            thread.return_value.start.assert_called_once()
