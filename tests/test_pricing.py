import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

from effortpilot.pricing import PriceSheet, lookup_multiplier


class PricingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.file = Path(directory.name) / "prices.json"

    def lookup(self, data, model="demo"):
        self.file.write_text(json.dumps(data), encoding="utf-8-sig")
        return lookup_multiplier(str(self.file), model)

    def test_flat_mapping(self):
        self.assertEqual(self.lookup({"demo": 0}), 0.0)
        self.assertEqual(self.lookup({"demo": 1.5}), 1.5)
        self.assertIsNone(self.lookup({"Demo": 1, "demo-v2": 1}))

    def test_new_api(self):
        sheet = {"success": True, "group_ratio": {"vip": 2}, "data": [
            {"model_name": "demo", "quota_type": 0, "model_ratio": 0.5, "completion_ratio": 4},
            {"model_name": "gratis", "model_ratio": 0},
            {"model_name": "fixed", "quota_type": 1, "model_price": 2, "model_ratio": 0},
            {"model_name": "tiers", "billing_mode": "tiered_expr", "model_ratio": 0},
            {"model_name": "plugin", "billing_plugin_variants": [{}], "model_ratio": 0},
            {"model_name": "absent"},
        ]}
        self.assertEqual(self.lookup(sheet), 0.5)
        self.assertEqual(self.lookup(sheet, "gratis"), 0)
        for model in ("fixed", "tiers", "plugin", "absent", "other"):
            with self.subTest(model=model):
                self.assertIsNone(self.lookup(sheet, model))

    def test_invalid_prices(self):
        for bad in (-1, False, None, float("inf"), float("nan"), "1", 10**500):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.lookup({"demo": bad})
        for bad in ([], {"success": False, "data": []}, {"data": [None]}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.lookup(bad)

    def test_invalid_or_large_file(self):
        with self.assertRaises(ValueError):
            lookup_multiplier(str(self.file), "demo")
        self.file.write_bytes(b"<html>")
        with self.assertRaises(ValueError):
            lookup_multiplier(str(self.file), "demo")
        with patch("effortpilot.pricing._MAX_BYTES", 5), self.assertRaisesRegex(ValueError, "MiB"):
            self.lookup({"demo": 1})

    @patch("socket.create_connection", side_effect=AssertionError("unexpected request"))
    def test_unsafe_urls_rejected_before_network(self, _):
        for source in ("http://private.invalid/api/pricing", "ftp://private.invalid/",
                       "https://user:private@localhost/", "https://localhost/?key=private"):
            with self.subTest(source=source), self.assertRaises(ValueError) as err:
                lookup_multiplier(source, "demo")
            self.assertNotIn("private", str(err.exception))

    def test_public_endpoint_sends_no_model_or_credentials_and_rejects_redirect(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                requests.append((self.path, self.headers.get("Authorization")))
                if self.path == "/api/pricing":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"data":[{"model_name":"demo","model_ratio":3.5}]}')
                else:
                    self.send_response(302)
                    self.send_header("Location", "/api/pricing")
                    self.end_headers()

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}"
                self.assertEqual(lookup_multiplier(url + "/api/pricing", "demo"), 3.5)
                with self.assertRaises(ValueError):
                    lookup_multiplier(url + "/redirect", "demo")
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(requests, [("/api/pricing", None), ("/redirect", None)])


class PriceCacheTests(unittest.TestCase):
    @patch("effortpilot.pricing.monotonic")
    @patch("effortpilot.pricing._read")
    def test_full_sheet_cached_across_models(self, read, clock):
        clock.return_value = 10
        read.side_effect = [b'{"a":0,"b":2}', b'{"b":3}']
        sheet = PriceSheet("prices.json")
        self.assertEqual(sheet.lookup("a"), 0)
        clock.return_value = 309
        self.assertEqual(sheet.lookup("b"), 2)
        self.assertIsNone(sheet.lookup("missing"))
        read.assert_called_once()
        clock.return_value = 310
        self.assertEqual(sheet.lookup("b"), 3)
        self.assertIsNone(sheet.lookup("a"))
        self.assertEqual(read.call_count, 2)

    @patch("effortpilot.pricing.monotonic")
    def test_failed_refresh_discards_prices_and_cools_down(self, clock):
        for ttl, failure, cooldown in [(300, OSError(), 15), (5, b"bad", 5)]:
            responses = [b'{"a":1}', failure, b'{"a":2}']
            with self.subTest(ttl=ttl), patch("effortpilot.pricing._read", side_effect=responses) as read:
                sheet = PriceSheet("prices.json", ttl)
                clock.return_value = 0
                self.assertEqual(sheet.lookup("a"), 1)
                for moment in (ttl, ttl + cooldown - 1):
                    clock.return_value = moment
                    with self.assertRaises(ValueError):
                        sheet.lookup("a")
                self.assertEqual(read.call_count, 2)
                clock.return_value = ttl + cooldown
                self.assertEqual(sheet.lookup("a"), 2)

    @patch("effortpilot.pricing._read", side_effect=[b'{"a":1}', b"bad", b'{"a":2}'])
    def test_ttl_zero_bypasses_cache_and_cooldown(self, read):
        sheet = PriceSheet("prices.json", 0)
        self.assertEqual(sheet.lookup("a"), 1)
        with self.assertRaises(ValueError):
            sheet.lookup("a")
        self.assertEqual(sheet.lookup("a"), 2)
        self.assertEqual(read.call_count, 3)

    @patch("effortpilot.pricing._read", return_value=b'{"a":1,"b":2}')
    def test_concurrent_lookups_share_download(self, read):
        sheet = PriceSheet("prices.json")
        start = threading.Barrier(6, timeout=5)

        def lookup_together(model):
            start.wait()
            return sheet.lookup(model)

        with ThreadPoolExecutor(max_workers=6) as pool:
            self.assertEqual(list(pool.map(lookup_together, "ababab")), [1, 2] * 3)
        read.assert_called_once()

    def test_invalid_ttl(self):
        for ttl in (-1, False, 1.5):
            with self.subTest(ttl=ttl), self.assertRaises(ValueError):
                PriceSheet("prices.json", ttl)
