"""Synthetic responses, a controlled clock and disposable local files only."""

import json
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from effortpilot.evidence import Evidence, channel
from effortpilot.meter import Observation


LEVELS = ("low", "medium", "high", "xhigh")
UPSTREAM = "https://synthetic.invalid/v1"


def success(effort=None):
    return Observation(completed=True, effort=effort, model="synthetic-model")


def rejected(*allowed):
    return Observation(rejected_effort=True, allowed_levels=allowed)


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_710_000_000.0
        self.enterContext(patch("effortpilot.evidence.time", SimpleNamespace(time=lambda: self.now)))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "evidence.json"
        self.key = Evidence.key(channel(UPSTREAM), "responses", "synthetic-model")
        self.store = Evidence()

    def test_confirmed_remapped_unconfirmed_and_rejected_are_distinct(self):
        for requested, reply in zip(LEVELS, (success("low"), success(), success("low"), rejected())):
            self.store.record(self.key, requested, reply, 200)
        self.assertEqual(self.store.report(self.key, LEVELS[::-1]), {
            "candidates": list(LEVELS), "levels": ["low", "medium"], "candidate_count": 4,
            "verified_levels": ["low"], "verified": 1, "unconfirmed": ["medium"],
            "rejected": ["xhigh"], "remapped": {"high": "low"},
        })
        self.assertEqual(self.store.report(self.key, ())["levels"], [])

    def test_candidates_are_validated_sorted_and_counted_once(self):
        self.store.record(self.key, "high", success("high"), 200)
        candidates = ["high", "bad", None, "high", "low", "low", {}]
        result = self.store.report(self.key, iter(candidates))
        self.assertEqual(result["candidates"], ["low", "high"])
        self.assertEqual(result["candidate_count"], 2)
        self.assertEqual(result["verified_levels"], ["high"])
        self.assertEqual(result["verified"], 1)

    def test_enumeration_only_narrows_candidates_until_newer_confirmation(self):
        self.store.record(self.key, "high", success("high"), 200, at=self.now - 5)
        self.store.record(self.key, "xhigh", rejected("high", "medium"), 400, at=self.now - 4)
        self.store.record(self.key, "medium", rejected("low", "ultra", "low", "invalid"), 422,
                          at=self.now - 3)
        self.assertEqual(self.store.report(self.key, LEVELS)["levels"], ["low"])
        self.assertEqual(self.store.report(self.key, LEVELS)["verified"], 0)
        self.store.record(self.key, "high", success("high"), 200)
        result = self.store.report(self.key, LEVELS)
        self.assertEqual(result["levels"], ["low", "high"])
        self.assertEqual(result["verified_levels"], ["high"])
        self.assertEqual(result["rejected"], ["medium", "xhigh"])

    def test_repeat_rejection_after_new_confirmation_refreshes_enumeration(self):
        self.store.record(self.key, "xhigh", rejected("low"), 400, at=self.now - 5)
        self.store.record(self.key, "high", success("high"), 200, at=self.now - 3)
        self.assertEqual(self.store.report(self.key, LEVELS)["levels"], ["low", "high"])
        self.store.record(self.key, "xhigh", rejected("low"), 400)
        self.assertEqual(self.store.report(self.key, LEVELS)["levels"], ["low"])

    def test_generic_errors_incomplete_responses_and_unknown_requests_are_ignored(self):
        original = self.store.report(self.key, LEVELS)
        for status in (301, 400, 401, 403, 408, 422, 429, 500, 503):
            self.store.record(self.key, "low", success("low"), status)
            self.store.record(self.key, "medium", Observation(), status)
            if status not in (400, 422):
                self.store.record(self.key, "high", rejected("low"), status)
        self.store.record(self.key, "medium", Observation(effort="medium"), 200)
        self.store.record(self.key, "high", success("high"), 200, at=float("nan"))
        for level in (None, "auto", "unknown", {}, []):
            self.store.record(self.key, level, rejected("low"), 400)
        self.assertEqual(self.store.report(self.key, LEVELS), original)

    def test_weak_evidence_never_overwrites_a_direct_result(self):
        self.store.record(self.key, "low", success("low"), 200)
        self.store.record(self.key, "high", rejected(), 400)
        self.store.record(self.key, "medium", success("low"), 200)
        original = self.store.report(self.key, LEVELS)
        self.now += 3600
        for level in LEVELS[:3]:
            self.store.record(self.key, level, success(), 200)
        self.assertEqual(self.store.report(self.key, LEVELS), original)

    def test_ttl_boundary_and_repeated_observation_refresh(self):
        store = Evidence(ttl=600)
        store.record(self.key, "high", success("high"), 200)
        store.record(self.key, "xhigh", rejected("low"), 400)
        self.now += 299
        store.record(self.key, "xhigh", rejected("low"), 400)
        self.now += 1
        store.record(self.key, "high", success("high"), 200)
        self.now += 299
        self.assertEqual(store.report(self.key, LEVELS)["rejected"], ["xhigh"])
        self.now += 1
        result = store.report(self.key, LEVELS)
        self.assertEqual(result["levels"], list(LEVELS))
        self.assertEqual(result["verified_levels"], ["high"])
        self.now += 300
        self.assertEqual(store.report(self.key, LEVELS)["verified"], 0)

    def test_newer_response_wins_under_concurrent_writes_and_survives_restart(self):
        store = Evidence(self.path)

        def write(item):
            level, age = item
            reply = rejected() if age else success(level)
            store.record(self.key, level, reply, 200, at=self.now - age)

        events = [(level, age) for age in (2, 0, 1) for level in LEVELS]
        with ThreadPoolExecutor(max_workers=4) as executor:
            list(executor.map(write, events))
        self.assertEqual(Evidence(self.path).report(self.key, LEVELS)["verified_levels"], list(LEVELS))
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(list(saved), [self.key])
        for level in LEVELS:
            self.assertEqual(saved[self.key][level], {"at": self.now, "result": level, "allowed": []})
        self.assertFalse(self.path.with_suffix(".tmp").exists())

    def test_unreadable_or_unwritable_cache_still_allows_in_memory_learning(self):
        for raw in ("{", "[]", "null"):
            self.path.write_text(raw, encoding="utf-8")
            self.assertEqual(Evidence(self.path).report(self.key, LEVELS)["levels"], list(LEVELS))
        store = Evidence(self.root / "absent" / "evidence.json")
        store.record(self.key, "low", success("low"), 200)
        self.assertEqual(store.report(self.key, LEVELS)["verified_levels"], ["low"])

    def test_invalid_and_future_rows_do_not_narrow_candidates(self):
        rows = {"low": {"result": "rejected", "at": self.now + 1},
                "medium": {"result": "high", "at": True},
                "high": {"result": "invalid", "at": self.now},
                "max": {"result": "rejected", "at": 10**500, "allowed": ["low"]},
                "xhigh": None,
                "unknown": {"result": "rejected", "at": self.now, "allowed": ["low"]}}
        self.path.write_text(json.dumps({self.key: rows}), encoding="utf-8")
        self.assertEqual(Evidence(self.path).report(self.key, LEVELS), self.store.report(self.key, LEVELS))

    def test_out_of_window_or_invalid_timestamps_cannot_displace_valid_evidence(self):
        store = Evidence(ttl=100)
        store.record(self.key, "high", success("high"), 200)
        for at in (self.now + 1, self.now - 100, 10**500, float("inf"), float("nan"), True, "bad"):
            with self.subTest(at=at):
                store.record(self.key, "high", rejected("low"), 422, at=at)
                self.assertEqual(store.report(self.key, LEVELS)["verified_levels"], ["high"])

    def test_malformed_cached_enumeration_does_not_disqualify_unrelated_candidates(self):
        row = {"result": "rejected", "at": self.now, "allowed": [{}, "unsupported", None]}
        self.path.write_text(json.dumps({self.key: {"high": row}}), encoding="utf-8")
        report = Evidence(self.path).report(self.key, LEVELS)
        self.assertEqual(report["rejected"], ["high"])
        self.assertEqual(report["levels"], ["low", "medium", "xhigh"])

    def test_persisted_history_is_bounded_and_keeps_new_observations(self):
        rows = {Evidence.key(str(i), "responses", "synthetic-model"):
                {"low": {"result": "low", "at": self.now, "allowed": []}} for i in range(260)}
        self.path.write_text(json.dumps(rows), encoding="utf-8")
        store = Evidence(self.path)
        store.record(self.key, "high", success("high"), 200)
        self.assertLessEqual(len(json.loads(self.path.read_text(encoding="utf-8"))), 256)
        self.assertEqual(Evidence(self.path).report(self.key, LEVELS)["verified_levels"], ["high"])

    def test_gateway_api_model_and_current_provider_are_isolated(self):
        self.assertEqual(channel(UPSTREAM), channel(UPSTREAM + "/"))
        database = self.root / "cc-switch.db"
        channel(UPSTREAM, self.root)
        self.assertFalse(database.exists())
        with closing(sqlite3.connect(database)) as db:
            db.executescript("""
                CREATE TABLE providers(id, app_type, is_current);
                INSERT INTO providers VALUES ('ignored', 'other', 1),
                    ('provider-a', 'codex', 1), ('provider-b', 'codex', 0);
            """)
            first = channel(UPSTREAM, self.root)
            db.execute("UPDATE providers SET is_current=1-is_current WHERE app_type='codex'")
            db.commit()
            second = channel(UPSTREAM, self.root)
        self.assertNotEqual(first, second)
        self.assertNotIn("provider-a", first)
        key = Evidence.key(first, "responses", "synthetic-model")
        self.store.record(key, "high", rejected(), 400)
        self.assertEqual(self.store.report(key, LEVELS)["rejected"], ["high"])
        for other in (Evidence.key(second, "responses", "synthetic-model"),
                      Evidence.key(first, "chat", "synthetic-model"),
                      Evidence.key(first, "responses", "another-model"),
                      Evidence.key(channel("https://another.invalid"), "responses", "synthetic-model")):
            self.assertEqual(self.store.report(other, LEVELS)["rejected"], [])
