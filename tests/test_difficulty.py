import unittest

from effortpilot.difficulty import assess


class DifficultyTests(unittest.TestCase):
    def test_bilingual_examples(self):
        groups = [
            (0, 22, [
                "你好！", "什么是死锁？", "帮我修改错别字",
                "把下面的函数格式化", "Translate this into Spanish: Good morning.",
                "Fix the typo in the heading", "What is a distributed system?",
            ]),
            (23, 47, [
                "写一个 Python 函数给列表去重，然后写单元测试。",
                "实现一个翻译工具", "Add pagination to this table", "Review this paragraph",
            ]),
            (48, 72, [
                "排查分布式系统的偶发死锁，然后写回归测试。",
                "设计一个缓存系统", "Diagnose an intermittent memory leak",
                "Design a distributed task queue",
                "1. Write the API\n2. Add unit tests\n3. Update docs",
            ]),
            (73, 100, [
                "修复重复扣款", "恢复误删的生产库", "删除生产数据库", "Resolve data corruption",
                "设计零停机迁移方案，保证数据一致性并支持回滚",
                "Design a zero-downtime production database migration with rollback.",
            ]),
        ]
        for low, high, prompts in groups:
            for prompt in prompts:
                with self.subTest(prompt=prompt):
                    result = assess(prompt)
                    self.assertTrue(low <= result.score <= high, result)
                    self.assertTrue(result.reasons)

    def test_pasted_examples_are_not_instructions(self):
        material = "线上故障，排查重复扣款，诊断死锁。\n" * 2000
        self.assertEqual(assess("翻译成英文：" + material), assess("翻译成英文"))
        self.assertEqual(assess("Summarize this\n" + material), assess("Summarize this"))
        self.assertEqual(assess("格式化下面的代码\n```\n" + material + "```"), assess("格式化下面的代码"))
        self.assertEqual(assess("Translate “production outage”"), assess("Translate"))
        self.assertEqual(assess("> 修复重复扣款\n请润色"), assess("请润色"))
        self.assertGreaterEqual(assess("~~~\n" + material + "~~~\n排查死锁").score, 48)

    def test_repetition_and_total_are_bounded(self):
        self.assertEqual(assess("排查死锁"), assess("排查死锁" * 1000))
        task = "排查线上重复扣款，重构分布式架构，然后迁移，然后证明复杂度。必须兼容，不能停机。"
        self.assertEqual(assess(task).score, 100)

    def test_explanations_do_not_reproduce_input(self):
        prompt = "排查客户 A71B5 的支付记录，然后重构代码。必须稳定，不能停机。"
        result = assess(prompt)
        self.assertNotIn("A71B5", repr(result))
        self.assertIn("包含多个步骤", result.reasons)
        self.assertIn("需要同时满足多项约束", result.reasons)

    def test_blank_input(self):
        for prompt in ("", " \r\n\t"):
            with self.assertRaises(ValueError):
                assess(prompt)
