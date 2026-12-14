import json
import tomllib
import unittest
from codecs import BOM_UTF8
from copy import deepcopy

from effortpilot.catalog import build_catalog, swap_settings


class CatalogTests(unittest.TestCase):
    def setUp(self):
        row = {
            "slug": "demo", "display_name": "示例", "default_reasoning_level": "ultra",
            "supported_reasoning_levels": [
                {"effort": level, "description": f"Use {level}"}
                for level in ("high", "low", "medium", "ultra")
            ],
            "additional": {"preserved": True},
        }
        self.catalog = {"models": [row, {**deepcopy(row), "slug": "demo-2"}], "unknown": [1, 2]}
        self.raw = BOM_UTF8 + json.dumps(self.catalog).encode()

    def test_exact_model_only_and_idempotent_verified_label(self):
        allowed = ("low", "medium", "high")
        out = build_catalog(self.raw, "demo", allowed, allowed)
        expected = deepcopy(self.catalog)
        row = expected["models"][0]
        row["display_name"] = "示例 · 自动（已验证 3 档）"
        row["default_reasoning_level"] = "medium"
        row["supported_reasoning_levels"].pop()
        self.assertEqual(json.loads(out), expected)
        self.assertEqual(json.loads(self.raw), self.catalog)
        self.assertEqual(build_catalog(out, "demo", allowed, allowed), out)

    def test_highest_when_medium_absent_and_keep_valid_default(self):
        for allowed, default in [(("high", "low"), "high"), (("medium", "ultra"), "ultra")]:
            row = json.loads(build_catalog(self.raw, "demo", allowed, allowed[:1]))["models"][0]
            self.assertEqual(row["default_reasoning_level"], default)
            self.assertEqual(row["display_name"], "示例 · 自动")

    def test_empty_list_no_op_and_invalid_catalogs_fail_closed(self):
        self.assertEqual(build_catalog(self.raw, "demo", (), ()), self.raw)
        duplicate = {"models": [self.catalog["models"][0]] * 2}
        for raw, model, levels in [
            (self.raw, "dem", ("high",)), (self.raw, "demo", ("max",)),
            (b"not-json", "demo", ("low",)), (b'{"models":{}}', "demo", ("low",)),
            (json.dumps(duplicate).encode(), "demo", ("low",)),
        ]:
            with self.assertRaises(ValueError):
                build_catalog(raw, model, levels, ())


class SwapSettingsTests(unittest.TestCase):
    def test_bom_comments_nested_tables_and_user_edits_survive_undo(self):
        old, new = r"C:\配置\models.json", r"D:\资料\automatic.json"
        raw = BOM_UTF8 + (
            f"  model_catalog_json  = '{old}'  # user path\r\n"
            'model_reasoning_effort= "ultra"\t# choose\r\n'
            "[profiles.other]\r\n"
            f"model_catalog_json = '{old}'\r\n"
            'model_reasoning_effort = "ultra"'
        ).encode()
        changed = swap_settings(raw, old, new, "ultra", "medium")
        expected = raw.replace(old.encode(), new.encode(), 1).replace(b'"ultra"', b'"medium"', 1)
        self.assertEqual(changed, expected)
        addition = b'\r\nnew_option = "my edit"\r\n'
        self.assertEqual(swap_settings(changed + addition, new, old, "medium", "ultra"), raw + addition)

    def test_quoted_keys_escaped_path_and_multiline_decoy(self):
        old, new = r'C:\old\catalog.json', r'C:\新目录\test #2.json'
        raw = (
            "description = '''example\n"
            f"model_catalog_json = {json.dumps(old)}\n"
            "'''\n"
            f'"model_catalog_json" = {json.dumps(old)} # actual path\n'
            "model_reasoning_effort = 'high'\n"
        ).encode()
        changed = swap_settings(raw, old, new)
        expected = tomllib.loads(raw.decode())
        expected["model_catalog_json"] = new
        self.assertEqual(tomllib.loads(changed.decode()), expected)
        self.assertEqual(swap_settings(changed, new, old), raw)

    def test_refuse_mismatch_or_missing_top_level_key(self):
        raw = b'model_catalog_json = "a"\nmodel_reasoning_effort = "low"'
        for content, args in [
            (raw, ("wrong", "b")), (b"[other]\n" + raw, ("a", "b")),
            (raw, ("a", "b", "high", "medium")), (raw, ("a", "b", "low")),
            (b"malformed", ("a", "b")), (raw, ("a", "")),
        ]:
            with self.assertRaises(ValueError):
                swap_settings(content, *args)
