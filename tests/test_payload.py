import unittest
from copy import deepcopy

from effortpilot.payload import apply_effort, can_set_effort, extract_task, patches


class ExtractTaskTests(unittest.TestCase):
    def test_responses_string_and_easy_message(self):
        self.assertEqual(extract_task({"input": "  翻译这段话  "}, "responses"), "翻译这段话")
        body = {"input": [
            {"type": "message", "role": "user", "content": "earlier"},
            {"role": "user", "content": [
                {"type": "input_text", "text": "  Part A "},
                {"type": "input_image", "image_url": "image"},
                {"type": "input_text", "text": "Part B"},
            ]},
            {"type": "function_call_output", "output": "unrelated"},
        ]}
        self.assertEqual(extract_task(body, "responses"), "Part A\nPart B")

    def test_chat_string_and_blocks(self):
        messages = [
            {"role": "developer", "content": "internal instructions"},
            {"role": "user", "content": "earlier"},
            {"role": "assistant", "content": "previous answer"},
            {"role": "user", "content": "newest"},
            {"role": "tool", "content": "tool output"},
        ]
        self.assertEqual(extract_task({"messages": messages}, "chat"), "newest")
        messages[3]["content"] = [
            {"type": "text", "text": "describe"},
            {"type": "image_url", "image_url": {}, "text": "ignore"},
            {"type": "text", "text": "this picture"},
        ]
        self.assertEqual(extract_task({"messages": messages}, "chat"), "describe\nthis picture")

    def test_no_text_in_latest_user_turn(self):
        for api, key in (("responses", "input"), ("chat", "messages")):
            for content in (
                None, "", "  ", 123, {}, [{"type": "input_image"}],
                [True, {"type": "text", "text": []}, {"type": [], "text": "ignore"}],
            ):
                body = {key: [
                    {"role": "user", "content": "never reuse this"},
                    {"role": "user", "content": content},
                ]}
                with self.subTest(api=api, content=content):
                    self.assertIsNone(extract_task(body, api))

    def test_no_users_or_malformed(self):
        roles = ["system", "developer", "assistant", "tool"]
        for api, key in (("responses", "input"), ("chat", "messages")):
            messages = [{"role": role, "content": "ignore"} for role in roles]
            for body in (None, {}, {key: {}}, {key: messages}, {key: [None, "text", 1]}):
                self.assertIsNone(extract_task(body, api))


class EffortTests(unittest.TestCase):
    def test_both_patch_shapes(self):
        self.assertEqual(patches("high"), {
            "responses": {"reasoning": {"effort": "high"}},
            "chat": {"reasoning_effort": "high"},
        })
        self.assertEqual(patches(None), {"responses": {}, "chat": {}})

    def test_keep_explicit_selection_including_null(self):
        for value in ("low", "none", None):
            for api, request in (
                ("responses", {"reasoning": {"effort": value}}),
                ("chat", {"reasoning_effort": value}),
            ):
                original = deepcopy(request)
                self.assertEqual(apply_effort(request, api, "high"), original)
                self.assertEqual(apply_effort(request, api, "high", override=True), patches("high")[api])
                self.assertEqual(request, original)

    def test_auto_is_replaced_or_removed(self):
        for api, request in (
            ("responses", {"reasoning": {"effort": "auto"}}),
            ("chat", {"reasoning_effort": "auto"}),
        ):
            original = deepcopy(request)
            self.assertEqual(apply_effort(request, api, "high"), patches("high")[api])
            self.assertEqual(apply_effort(request, api, None), {})
            self.assertEqual(request, original)

    def test_preserve_unrelated_fields(self):
        body = {"reasoning": {"summary": "auto", "effort": "auto"}, "stream": True}
        original = deepcopy(body)
        updated = apply_effort(body, "responses", "medium")
        self.assertEqual(updated, {"reasoning": {"summary": "auto", "effort": "medium"}, "stream": True})
        cleaned = apply_effort(body, "responses", None)
        self.assertEqual(cleaned, {"reasoning": {"summary": "auto"}, "stream": True})
        self.assertEqual(apply_effort(cleaned, "responses", "medium"), updated)
        self.assertEqual(body, original)

    def test_null_reasoning_is_preserved_unless_overridden(self):
        request = {"reasoning": None}
        self.assertEqual(apply_effort(request, "responses", "high"), request)
        self.assertEqual(apply_effort(request, "responses", "high", override=True), patches("high")["responses"])

    def test_persistent_reasoning_precludes_fixed_effort(self):
        for value in (None, {}, True):
            persistent = {"experimental": {"persistent": value}}
            request = {"reasoning": persistent}
            automatic = {"reasoning": {**persistent, "effort": "auto"}}
            for override in (False, True):
                for body in (request, automatic):
                    self.assertEqual(apply_effort(body, "responses", "high", override=override), request)
            self.assertEqual(automatic["reasoning"]["effort"], "auto")


class ConfigurationUpdateTests(unittest.TestCase):
    user = {"role": "user", "content": "latest"}
    old = {"type": "configuration_update", "reasoning": {"effort": "high"}}
    new = {"type": "configuration_update", "reasoning": {"effort": "low"}}

    def test_add_update_for_latest_turn_without_rewriting_history(self):
        history = [self.old, {"type": "message", "role": "user", "content": "earlier"},
                   {"role": "assistant", "content": "previous answer"}]
        tail = [{"type": "function_call_output", "output": "ok"}]
        body = {"reasoning": {"effort": "medium"}, "input": [*history, self.user, *tail]}
        original = deepcopy(body)
        self.assertFalse(can_set_effort(body, "responses"))
        self.assertEqual(apply_effort(body, "responses", "low"), original)
        self.assertTrue(can_set_effort(body, "responses", override=True))
        result = apply_effort(body, "responses", "low", override=True)
        self.assertEqual(result, {**original, "input": [*history, self.new, self.user, *tail]})
        self.assertEqual(apply_effort(result, "responses", "low", override=True), result)
        self.assertEqual(apply_effort(body, "responses", None, override=True), original)
        self.assertEqual(body, original)

    def test_replace_adjacent_setting_and_keep_unrelated_fields(self):
        update = {"type": "configuration_update", "id": "cu_1", "text": {"format": {"type": "text"}},
                  "reasoning": {"effort": None, "experimental": {}}}
        body = {"input": [update, self.user]}
        original = deepcopy(body)
        self.assertFalse(can_set_effort(body, "responses"))
        result = apply_effort(body, "responses", "low", override=True)
        expected = deepcopy(original)
        expected["input"][0]["reasoning"]["effort"] = "low"
        self.assertEqual(result, expected)
        self.assertEqual(body, original)

    def test_text_only_update_does_not_change_original_routing(self):
        body = {"input": [{"type": "configuration_update", "text": {"format": {"type": "text"}}},
                          self.user]}
        self.assertEqual(apply_effort(body, "responses", "low"), {**body, "reasoning": {"effort": "low"}})

    def test_skip_ambiguous_late_or_persistent_updates(self):
        persistent = {"experimental": {"persistent": {"deadline": "24h"}}}
        requests = [
            {"input": [self.old]},
            {"input": [self.old, self.user, self.new]},
            {"input": [self.old, self.user], "reasoning": persistent},
            {"input": [{"type": "configuration_update", "reasoning": persistent}, self.user]},
            {"input": [{**self.old, "agent_id": "one"}, {**self.user, "agent_id": "two"}]},
        ]
        for body in requests:
            with self.subTest(body=body):
                self.assertFalse(can_set_effort(body, "responses", override=True))
                self.assertEqual(apply_effort(body, "responses", "low", override=True), body)
