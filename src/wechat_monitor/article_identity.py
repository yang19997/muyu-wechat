"""从微信文章 URL 生成稳定、可去重的文章身份。"""

from dataclasses import dataclass
import hashlib
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


WECHAT_HOST = "mp.weixin.qq.com"
STABLE_QUERY_KEYS = ("__biz", "mid", "idx", "sn")

# chksm 不是文章身份的一部分，但部分文章在公开访问时仍需要它。
# 只把它保留在清理后的可打开 URL 中，不参与去重指纹。
OPTIONAL_CONTENT_QUERY_KEYS = ("chksm",)


class ArticleIdentityError(ValueError):
    """URL 无法安全转换成稳定文章身份。"""


@dataclass(frozen=True)
class ArticleIdentity:
    """清理后的文章 URL 及其稳定指纹。"""

    canonical_url: str
    fingerprint: str
    strategy: str


def _fingerprint(stable_key: str) -> str:
    return hashlib.sha256(stable_key.encode("utf-8")).hexdigest()


def build_article_identity(raw_url: str) -> ArticleIdentity:
    """移除分享和会话参数，并为同一篇文章生成相同指纹。

    微信复制出的链接可能附带 scene、pass_ticket、uin 等参数。它们会随
    分享方式和登录会话变化，既不能用于去重，也不应该被长期保存。
    """

    parsed = urlsplit(raw_url.strip())
    if parsed.scheme.casefold() not in {"http", "https"}:
        raise ArticleIdentityError("文章 URL 必须使用 HTTP(S)")
    if (parsed.hostname or "").casefold() != WECHAT_HOST:
        raise ArticleIdentityError("不是微信官方文章域名")
    if parsed.username or parsed.password or parsed.port:
        raise ArticleIdentityError("文章 URL 不能包含用户信息或端口")

    path = parsed.path or ""
    query_items = parse_qsl(parsed.query, keep_blank_values=True)
    query_values: dict[str, str] = {}
    for key, value in query_items:
        # 同一个关键字段重复出现时含义不明确，不能凭顺序猜一个。
        if key in query_values and query_values[key] != value:
            raise ArticleIdentityError(f"文章 URL 包含冲突参数：{key}")
        query_values[key] = value

    if path == "/s":
        missing = [key for key in STABLE_QUERY_KEYS if not query_values.get(key)]
        if missing:
            raise ArticleIdentityError(
                "文章 URL 缺少稳定字段：" + ", ".join(missing)
            )

        stable_values = tuple(query_values[key] for key in STABLE_QUERY_KEYS)
        stable_key = "wechat-query:" + ":".join(stable_values)
        kept_keys = STABLE_QUERY_KEYS + OPTIONAL_CONTENT_QUERY_KEYS
        clean_query = [(key, query_values[key]) for key in kept_keys if query_values.get(key)]
        canonical_url = urlunsplit(
            ("https", WECHAT_HOST, path, urlencode(clean_query), "")
        )
        return ArticleIdentity(
            canonical_url=canonical_url,
            fingerprint=_fingerprint(stable_key),
            strategy="wechat_stable_params",
        )

    if path.startswith("/s/") and len(path) > len("/s/"):
        # 短路径本身就是公开文章标识。所有查询参数都视为分享参数丢弃。
        canonical_url = urlunsplit(("https", WECHAT_HOST, path, "", ""))
        stable_key = f"wechat-short-path:{path}"
        return ArticleIdentity(
            canonical_url=canonical_url,
            fingerprint=_fingerprint(stable_key),
            strategy="wechat_short_path",
        )

    raise ArticleIdentityError("不是支持的微信文章路径")
