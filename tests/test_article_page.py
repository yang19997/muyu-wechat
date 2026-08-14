import unittest

from src.wechat_monitor.article_page import (
    ArticlePageError,
    WeChatArticleMetadata,
    is_wechat_article_url,
    parse_wechat_article_page,
    validate_article_metadata,
)


SAMPLE_PAGE = """
<html>
  <head>
    <meta property="og:title" content="端午节新品发布" />
  </head>
  <body>
    <a id="js_name">\n      新智元\n    </a>
    <script>var createTime = '2026-08-02 08:10';</script>
    <div id="js_content">这段正文不应该出现在解析结果中。</div>
  </body>
</html>
"""


class ArticlePageTests(unittest.TestCase):
    def test_only_official_wechat_article_urls_are_allowed(self) -> None:
        self.assertTrue(is_wechat_article_url("https://mp.weixin.qq.com/s/example-token"))
        self.assertTrue(is_wechat_article_url("https://mp.weixin.qq.com/s?__biz=example"))
        self.assertFalse(is_wechat_article_url("https://example.com/s/example-token"))
        self.assertFalse(
            is_wechat_article_url("https://mp.weixin.qq.com.example.com/s/example-token")
        )

    def test_parser_extracts_metadata_without_returning_body(self) -> None:
        metadata = parse_wechat_article_page(SAMPLE_PAGE)
        self.assertEqual(metadata.title, "端午节新品发布")
        self.assertEqual(metadata.account_name, "新智元")
        self.assertEqual(metadata.published_at, "2026-08-02 08:10")
        self.assertNotIn("正文", repr(metadata))

    def test_matching_title_and_account_pass_validation(self) -> None:
        metadata = WeChatArticleMetadata(
            title="端午节新品发布",
            account_name="新智元",
        )
        result = validate_article_metadata(
            metadata,
            expected_title="端午节新品发布",
            expected_account_names=("新智元",),
        )
        self.assertTrue(result.is_valid)

    def test_wrong_account_fails_validation(self) -> None:
        metadata = WeChatArticleMetadata(
            title="端午节新品发布",
            account_name="无关公众号",
        )
        result = validate_article_metadata(
            metadata,
            expected_title="端午节新品发布",
            expected_account_names=("新智元",),
        )
        self.assertFalse(result.is_valid)
        self.assertIn("公众号", result.reason)

    def test_missing_account_name_is_an_explicit_failure(self) -> None:
        with self.assertRaisesRegex(ArticlePageError, "缺少公众号名称"):
            parse_wechat_article_page(
                '<meta property="og:title" content="只有标题">'
            )


if __name__ == "__main__":
    unittest.main()
