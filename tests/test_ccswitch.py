import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from effortpilot.ccswitch import load_prices


class CCSwitchTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="effortpilot #测试 ")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.db = self.directory / "cc-switch.db"
        self.sheet = self.directory / "model-pricing.json"

    def database(self, sql):
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript(sql)
            db.commit()

    def sheet_with(self, rows):
        self.sheet.write_text(json.dumps({"models": rows}), encoding="utf-8-sig")

    def test_database_priority_provider_filter_and_custom_reference(self):
        self.database("""
            CREATE TABLE model_pricing(model_id, input_cost_per_million);
            INSERT INTO model_pricing VALUES ('test', '6.0'), ('free', 0), ('unknown', NULL);
            CREATE TABLE providers(app_type, is_current, cost_multiplier);
            INSERT INTO providers VALUES ('other', 1, 9), ('codex', 0, 8), ('codex', 1, '1.5');
            CREATE TABLE proxy_config(app_type, default_cost_multiplier);
            INSERT INTO proxy_config VALUES ('codex', 7);
        """)
        self.sheet.write_text("not JSON", encoding="utf-8")
        with patch("effortpilot.ccswitch.sqlite3.connect", wraps=sqlite3.connect) as connect:
            self.assertEqual(load_prices(self.directory), {"test": 4.5, "free": 0})
            self.assertTrue(connect.call_args.args[0].endswith("?mode=ro"))
            self.assertIs(connect.call_args.kwargs["uri"], True)
        self.assertEqual(load_prices(self.directory, baseline=3), {"test": 3, "free": 0})

    def test_empty_database_prices_use_json_and_proxy_default(self):
        self.sheet_with([{"modelId": "test", "inputCostPerMillion": "4"}])
        self.database("""
            CREATE TABLE model_pricing(model_id, input_cost_per_million);
            CREATE TABLE providers(app_type, is_current, cost_multiplier);
            INSERT INTO providers VALUES ('codex', 1, ' ');
            CREATE TABLE proxy_config(app_type, default_cost_multiplier);
            INSERT INTO proxy_config VALUES ('other', 5), ('codex', '0.5');
        """)
        self.assertEqual(load_prices(self.directory), {"test": 1})
        self.database("UPDATE providers SET cost_multiplier=0;")
        self.assertEqual(load_prices(self.directory), {"test": 0})
        self.database("UPDATE providers SET cost_multiplier=NULL; UPDATE proxy_config SET default_cost_multiplier=NULL;")
        self.assertEqual(load_prices(self.directory), {"test": 2})

    def test_json_alone_does_not_create_database(self):
        self.sheet_with([{"modelId": "test", "inputCostPerMillion": 3}])
        self.assertEqual(load_prices(self.directory), {"test": 1.5})
        self.assertFalse(self.db.exists())

    def test_missing_tables_and_invalid_provider(self):
        self.sheet_with([{"modelId": "test", "inputCostPerMillion": 2}])
        self.database("CREATE TABLE providers(app_type, is_current, cost_multiplier);")
        self.assertEqual(load_prices(self.directory), {"test": 1})
        self.database("INSERT INTO providers VALUES ('codex', 1, '-3');")
        with self.assertRaises(ValueError):
            load_prices(self.directory)

    def test_invalid_or_unavailable_prices(self):
        with self.assertRaises(ValueError):
            load_prices(self.directory)
        for rows in (None, [], [None], [{}], [{"modelId": "no-price"}],
                     [{"modelId": "", "inputCostPerMillion": 3}]):
            self.sheet_with(rows)
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                load_prices(self.directory)
        for cost in (None, True, -1, "nan", "inf", "invalid", " "):
            self.sheet_with([{"modelId": "test", "inputCostPerMillion": cost}])
            with self.subTest(cost=cost), self.assertRaises(ValueError):
                load_prices(self.directory)

    def test_invalid_reference(self):
        self.sheet_with([{"modelId": "test", "inputCostPerMillion": 2}])
        for value in (0, -2, float("nan"), float("inf"), True, None):
            with self.subTest(baseline=value), self.assertRaises(ValueError):
                load_prices(self.directory, baseline=value)
