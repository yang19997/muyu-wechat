import unittest

from src.wechat_monitor.article_identity import (
    ArticleIdentityError,
    build_article_identity,
)


class ArticleIdentityTests(unittest.TestCase):
    def test_tracking_parameters_do_not_change_fingerprint(self) -> None:
        first = build_article_identity(
            "https://mp.weixin.qq.com/s?__biz=biz&mid=10&idx=2&sn=abc&scene=1&uin=secret"
        )
        second = build_article_identity(
            "http://mp.weixin.qq.com/s?sn=abc&idx=2&mid=10&__biz=biz&scene=99"
        )

        self.assertEqual(first.fingerprint, second.fingerprint)
        self.assertNotIn("scene", first.canonical_url)
        self.assertNotIn("uin", first.canonical_url)
        self.assertTrue(first.canonical_url.startswith("https://"))

    def test_chksm_is_kept_for_openability_but_not_identity(self) -> None:
        with_chksm = build_article_identity(
            "https://mp.weixin.qq.com/s?__biz=b&mid=1&idx=1&sn=s&chksm=keep"
        )
        without_chksm = build_article_identity(
            "https://mp.weixin.qq.com/s?__biz=b&mid=1&idx=1&sn=s"
        )

        self.assertEqual(with_chksm.fingerprint, without_chksm.fingerprint)
        self.assertIn("chksm=keep", with_chksm.canonical_url)

    def test_short_path_drops_all_query_parameters(self) -> None:
        identity = build_article_identity(
            "https://mp.weixin.qq.com/s/public-token?scene=1&pass_ticket=secret#wechat_redirect"
        )

        self.assertEqual(
            identity.canonical_url,
            "https://mp.weixin.qq.com/s/public-token",
        )
        self.assertEqual(identity.strategy, "wechat_short_path")

    def test_incomplete_query_identity_is_rejected(self) -> None:
        with self.assertRaisesRegex(ArticleIdentityError, "缺少稳定字段"):
            build_article_identity("https://mp.weixin.qq.com/s?__biz=b&mid=1")

    def test_lookalike_domain_is_rejected(self) -> None:
        with self.assertRaisesRegex(ArticleIdentityError, "微信官方"):
            build_article_identity(
                "https://mp.weixin.qq.com.example.com/s?__biz=b&mid=1&idx=1&sn=s"
            )


if __name__ == "__main__":
    unittest.main()
