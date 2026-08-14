"""废弃方案回归测试：旧观察模型不属于当前扫描验收。"""

import unittest

from src.wechat_monitor.models import ArticleObservation


class ArticleObservationTests(unittest.TestCase):
    def test_short_source_label_text_is_allowed(self) -> None:
        observation = ArticleObservation(
            account_name="APPSO",
            title="测试标题",
            source_label_text="今天 公众号文章卡片",
        )
        self.assertEqual(observation.source_label_text, "今天 公众号文章卡片")

    def test_article_body_cannot_be_saved_as_source_label_text(self) -> None:
        with self.assertRaisesRegex(ValueError, "不得保存文章正文"):
            ArticleObservation(
                account_name="APPSO",
                title="测试标题",
                source_label_text="正文" * 251,
            )


if __name__ == "__main__":
    unittest.main()
