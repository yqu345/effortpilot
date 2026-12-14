import unittest

from effortpilot.preference import requested_level


class PreferenceTests(unittest.TestCase):
    def test_user_directives_in_chinese(self):
        examples = {
            "用 high 思考，帮我排查死锁": "high",
            "用最高档推理": "highest",
            "请用最低档": "lowest",
            "思考强度设为 high": "high",
            "本次请用 HIGH 档推理并回答问题": "high",
            "请将推理强度调到最高档，检查代码。": "highest",
            "这次把思考强度设置为中等。": "medium",
            "请用超高强度推理，检查这个方案": "xhigh",
            "请使用低档思考帮我解决问题": "low",
            "推理强度：低\n帮我排版": "low",
        }
        for task, expected in examples.items():
            with self.subTest(task=task):
                self.assertEqual(requested_level(task), expected)

    def test_english_and_explicit_tags(self):
        for level in ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra",
                      "highest", "lowest"):
            for task in (f"[effort={level}]请帮我改代码", f"reasoning effort: {level}",
                         f"USE {level.upper()} REASONING EFFORT", f"请使用{level}思考"):
                with self.subTest(task=task):
                    self.assertEqual(requested_level(task), level)
        self.assertEqual(requested_level("Please use the highest reasoning effort to solve it"), "highest")
        self.assertEqual(requested_level("Set reasoning effort to minimum. Explain this."), "lowest")
        self.assertEqual(requested_level("\n  [ effort = LOW ] Write a test."), "low")
        self.assertEqual(requested_level("reasoning effort: xhigh\nLong task" + "x" * 5000), "xhigh")

    def test_documentation_quotation_examples_and_translation(self):
        for task in (
            '“用 high 思考，帮我检查代码”', '"reasoning effort: high"', "> 请用最高档推理",
            "文档写着：思考强度设为 high", "例如，请用最低档", "用最高档推理是什么意思？",
            "思考强度设为 high 的示例", "[effort=low] 这个词什么意思？",
            "Reasoning effort: high means that...", "Use high reasoning effort? Is that correct?",
            "[effort=low](guide.md)", "Translate: use high reasoning effort",
            "翻译成英文：请用最低档", "请把“用 high 思考”翻译为英文", "写一份文档\n[effort=ultra]",
            "For example, use high reasoning effort", "[effort=low] means what?",
        ):
            with self.subTest(task=task):
                self.assertIsNone(requested_level(task))

    def test_negations_ordinary_words_code_and_ambiguous_requests(self):
        for task in (
            "", "   ", "high", "不要用 high 思考", "请别用最高档", "请不要把思考强度设为 high",
            "不需要推理强度设为 low", "思考强度设为 high 还是 low？",
            "Don't use high reasoning effort", "Use high reasoning effort or low reasoning effort",
            "This is a high priority task", "Use high priority", "用最高档位的风扇散热",
            "Use high reasoning model", "model = 'gpt-high'", "请用 high 模型思考",
            "reasoning effort: high-speed", "reasoning effort: higher", "reasoning effort: high_v2",
            "~~~\n请用最高档推理\n~~~", "```text\n[effort=high]\n```", "`[effort=high]`",
            "    reasoning effort: high", "reasoning_effort = 'high'", '{"reasoning":{"effort":"high"}}',
            "[effort=unknown]", "[effort=auto]", "Summarize\nreasoning effort: high",
        ):
            with self.subTest(task=task):
                self.assertIsNone(requested_level(task))
