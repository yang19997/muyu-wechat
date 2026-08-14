"""废弃方案回归测试：旧关键词过滤不属于当前扫描验收。"""

import unittest

from src.wechat_monitor.filters import evaluate_title


class FilterTests(unittest.TestCase):
    def test_low_value_title_is_skipped(self) -> None:
        decision = evaluate_title("节日海报祝福")
        self.assertEqual(decision.status, "skip")
        self.assertIn("节日", decision.matched_terms)

    def test_high_value_term_overrides_low_value_term(self) -> None:
        decision = evaluate_title("端午节新品发布")
        self.assertEqual(decision.status, "keep")
        self.assertIn("新品", decision.matched_terms)

    def test_pure_video_card_is_skipped(self) -> None:
        decision = evaluate_title("品牌动态", card_type="pure_video")
        self.assertEqual(decision.status, "skip")

    def test_unknown_title_requires_review(self) -> None:
        decision = evaluate_title("品牌与消费者的一次对话")
        self.assertEqual(decision.status, "review")


if __name__ == "__main__":
    unittest.main()
