"""废弃方案回归测试：旧 Hermes 拼装不属于当前扫描验收。"""

import unittest

from src.wechat_monitor.hermes_payload import build_hermes_payload
from src.wechat_monitor.models import ArticleObservation


class HermesPayloadTests(unittest.TestCase):
    def test_payload_contains_article_metadata_and_url(self) -> None:
        article = ArticleObservation(
            account_name="APPSO",
            brand_name="APPSO",
            title="新品发布",
            published_at="2026-08-01 10:30",
            url="https://example.com/article",
        )
        payload = build_hermes_payload([article], run_date="2026-08-01")
        self.assertIn("APPSO", payload)
        self.assertIn("新品发布", payload)
        self.assertIn("https://example.com/article", payload)

    def test_invalid_url_is_not_sent(self) -> None:
        article = ArticleObservation(account_name="测试账号", title="测试", url="not-a-url")
        payload = build_hermes_payload([article], run_date="2026-08-01")
        self.assertIn("没有可提交的有效文章 URL", payload)
        self.assertNotIn("not-a-url", payload)


if __name__ == "__main__":
    unittest.main()
