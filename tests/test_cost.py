import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from effortpilot.cost import Cost, quote


class CostTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="费用 # ")))
        self.path = self.root / "cc-switch.db"
        self.db = self.enterContext(closing(sqlite3.connect(self.path)))
        self.db.executescript("""
            CREATE TABLE model_pricing(model_id TEXT PRIMARY KEY, input_cost_per_million TEXT,
                output_cost_per_million TEXT, cache_read_cost_per_million TEXT,
                cache_creation_cost_per_million TEXT);
            INSERT INTO model_pricing VALUES ('demo', '2', '8', '0.2', '2.5');
            CREATE TABLE providers(app_type, is_current, cost_multiplier);
            INSERT INTO providers VALUES ('other',1,20), ('codex',0,40), ('codex',1,'1.5');
            CREATE TABLE proxy_config(app_type, default_cost_multiplier);
            INSERT INTO proxy_config VALUES ('codex',2);
            CREATE TABLE proxy_request_logs(
                request_id INTEGER PRIMARY KEY, app_type TEXT, model TEXT, request_model TEXT,
                pricing_model TEXT, input_tokens INTEGER, output_tokens INTEGER,
                cache_read_tokens INTEGER, cache_creation_tokens INTEGER,
                input_token_semantics INTEGER, total_cost_usd TEXT, latency_ms INTEGER,
                status_code INTEGER, cost_multiplier TEXT, created_at INTEGER, data_source TEXT);
        """)

    def log(self, **changes):
        row = dict(app_type="codex", model="demo", request_model="demo", pricing_model="demo",
                   input_tokens=1000, output_tokens=100, cache_read_tokens=400,
                   cache_creation_tokens=0, input_token_semantics=1, total_cost_usd="0.01234000",
                   latency_ms=8000, status_code=200, cost_multiplier="3", created_at=1008,
                   data_source="proxy")
        row.update(changes)
        names = ", ".join(row)
        self.db.execute(f"INSERT INTO proxy_request_logs ({names}) VALUES ({','.join('?' * len(row))})",
                        tuple(row.values()))
        self.db.commit()

    def cost(self, **changes):
        args = dict(model="demo", input_tokens=1000, output_tokens=100, cached_tokens=400,
                    started=1000.4, finished=1008.4)
        args.update(changes)
        return quote(self.root, **args)

    def test_unique_logged_amount_is_never_multiplied_twice(self):
        self.log(model="demo-versioned")
        with patch("effortpilot.cost.sqlite3.connect", wraps=sqlite3.connect) as connect:
            self.assertEqual(self.cost(), Cost("0.01234", "ccswitch"))
            self.assertTrue(connect.call_args.args[0].endswith("?mode=ro"))
            self.assertTrue(connect.call_args.kwargs["uri"])
        self.log(request_model=None)
        self.assertEqual(self.cost(), Cost("0.00312", "estimate"))

    def test_normalizes_ccswitch_total_fresh_and_legacy_input_counts(self):
        for semantics, logged_input in ((0, 900), (1, 1000), (2, 500)):
            with self.subTest(semantics=semantics):
                self.db.execute("DELETE FROM proxy_request_logs")
                self.log(input_token_semantics=semantics, input_tokens=logged_input,
                         cache_creation_tokens=100)
                self.assertEqual(self.cost(cache_write_tokens=100), Cost("0.01234", "ccswitch"))
                self.assertEqual(self.cost(), Cost("0.00312", "estimate"))

    def test_rejects_other_requests_even_with_similar_costs(self):
        for change in (
            dict(app_type="claude"), dict(data_source="session"), dict(status_code=429),
            dict(created_at=999), dict(created_at=1017), dict(latency_ms=50),
            dict(request_model="Demo"), dict(request_model="demo-mini"),
            dict(cache_read_tokens=399), dict(input_tokens=1001), dict(output_tokens=101),
            dict(input_token_semantics=9),
        ):
            self.log(**change)
        self.assertEqual(self.cost(), Cost("0.00312", "estimate"))
        self.log()
        self.assertEqual(self.cost(), Cost("0.01234", "ccswitch"))

    def test_estimate_splits_cache_rates_and_uses_default_multiplier(self):
        self.assertEqual(self.cost(cache_write_tokens=100), Cost("0.003195", "estimate"))
        self.db.executescript("UPDATE providers SET cost_multiplier = NULL;")
        self.assertEqual(self.cost(), Cost("0.00416", "estimate"))
        self.db.executescript("DROP TABLE proxy_config; DROP TABLE proxy_request_logs;")
        self.assertEqual(self.cost(), Cost("0.00208", "estimate"))

    def test_missing_cache_information_never_claims_logged_cost(self):
        self.log(cache_read_tokens=0)
        self.assertEqual(self.cost(cached_tokens=None), Cost("0.0042", "estimate"))
        self.assertEqual(self.cost(cached_tokens=0), Cost("0.01234", "ccswitch"))

    def test_zero_log_is_not_evidence_of_a_free_call(self):
        self.log(total_cost_usd="0")
        self.assertEqual(self.cost(), Cost("0.00312", "estimate"))
        self.db.executescript("UPDATE providers SET cost_multiplier = 0;")
        self.assertEqual(self.cost(), Cost("0", "ccswitch"))
        self.db.executescript("DELETE FROM model_pricing;")
        self.assertEqual(self.cost(), Cost(None, "unknown"))

    def test_invalid_usage_and_incomplete_prices(self):
        for change in (
            dict(input_tokens=None), dict(output_tokens=None), dict(input_tokens=True),
            dict(cached_tokens=-1), dict(output_tokens=-1), dict(input_tokens=200),
            dict(cache_write_tokens=601), dict(input_tokens=0, output_tokens=0, cached_tokens=0),
            dict(model="other"),
        ):
            with self.subTest(change=change):
                self.assertEqual(self.cost(**change), Cost(None, "unknown"))
        self.db.executescript("UPDATE model_pricing SET cache_read_cost_per_million = NULL;")
        self.assertEqual(self.cost(), Cost(None, "unknown"))
        self.assertEqual(self.cost(cached_tokens=0), Cost("0.0042", "estimate"))
        self.db.executescript("UPDATE providers SET cost_multiplier = 'NaN';")
        self.assertEqual(self.cost(cached_tokens=0), Cost(None, "unknown"))

    def test_codex_long_context_and_priority_prices(self):
        self.db.executescript("UPDATE model_pricing SET model_id='gpt-6.3-astra';")
        result = self.cost(model="gpt-6.3-astra", input_tokens=300000, output_tokens=1000,
                           cached_tokens=100000, service_tier="priority")
        self.assertEqual(result, Cost("2.556", "estimate"))

    def test_missing_database_is_not_created(self):
        with TemporaryDirectory() as temp:
            path = Path(temp)
            self.assertEqual(quote(path, "demo", 1, 2, 0, 1), Cost(None, "unknown"))
            self.assertEqual(list(path.iterdir()), [])
