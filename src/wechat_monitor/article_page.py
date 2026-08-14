"""校验从 PC 微信复制出的公众号文章链接。

这个模块只读取公开文章页中的标题、公众号名称和发布时间，用来确认
“复制到的链接是不是刚才看到的那篇文章”。它不会解析、保存或发送正文。
"""

from dataclasses import dataclass
from html.parser import HTMLParser
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen


WECHAT_ARTICLE_HOST = "mp.weixin.qq.com"
MAX_PAGE_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class WeChatArticleMetadata:
    """公开文章页中用于交叉核对的少量信息。"""

    title: str
    account_name: str
    published_at: str = ""


@dataclass(frozen=True)
class ArticleValidation:
    """一次 URL 校验的结果；失败原因可以直接写入 POC 记录。"""

    is_valid: bool
    reason: str
    metadata: WeChatArticleMetadata | None = None


class ArticlePageError(RuntimeError):
    """文章页无法安全读取或无法解析。"""


def _normalize_text(value: str) -> str:
    """压缩页面排版产生的空白，避免把换行误判成标题变化。"""

    return " ".join(value.replace("\xa0", " ").split())


def is_wechat_article_url(url: str) -> bool:
    """只接受微信官方文章域名下的 HTTP(S) 文章链接。

    使用 parsed.hostname 做完整域名比较，不能用简单的字符串包含判断，
    否则 `mp.weixin.qq.com.example.com` 也可能被错误接受。
    """

    parsed = urlparse(url.strip())
    return (
        parsed.scheme.casefold() in {"http", "https"}
        and (parsed.hostname or "").casefold() == WECHAT_ARTICLE_HOST
        and (parsed.path == "/s" or parsed.path.startswith("/s/"))
    )


class _ArticleMetadataParser(HTMLParser):
    """使用标准库解析明确的 HTML 字段，不从正文猜测公众号。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self._inside_account_name = False
        self._account_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag.casefold() == "meta" and attributes.get("property") == "og:title":
            self.title = _normalize_text(attributes.get("content") or "")

        # 微信公开文章页把公众号名称放在 id=js_name 的元素中。
        # og:article:author 可能是文章署名，不能把它当成公众号名称。
        if attributes.get("id") == "js_name":
            self._inside_account_name = True

    def handle_endtag(self, tag: str) -> None:
        if self._inside_account_name and tag.casefold() in {"a", "span"}:
            self._inside_account_name = False

    def handle_data(self, data: str) -> None:
        if self._inside_account_name:
            self._account_parts.append(data)

    @property
    def account_name(self) -> str:
        return _normalize_text("".join(self._account_parts))


def parse_wechat_article_page(page_html: str) -> WeChatArticleMetadata:
    """从公开页面提取校验字段，不返回正文内容。"""

    parser = _ArticleMetadataParser()
    parser.feed(page_html)

    # 发布时间在微信页面脚本中有稳定的 createTime 字段；取不到时保留为空，
    # 因为标题和公众号仍然可以完成链接归属校验。
    time_match = re.search(
        r"\bvar\s+createTime\s*=\s*(['\"])(?P<time>.*?)\1\s*;",
        page_html,
        flags=re.DOTALL,
    )
    published_at = _normalize_text(time_match.group("time")) if time_match else ""

    if not parser.title:
        raise ArticlePageError("公开文章页缺少标题")
    if not parser.account_name:
        raise ArticlePageError("公开文章页缺少公众号名称")

    return WeChatArticleMetadata(
        title=parser.title,
        account_name=parser.account_name,
        published_at=published_at,
    )


def validate_article_metadata(
    metadata: WeChatArticleMetadata,
    *,
    expected_title: str,
    expected_account_names: tuple[str, ...],
) -> ArticleValidation:
    """把公开页面元数据与 PC 微信观察结果交叉核对。"""

    observed_title = _normalize_text(expected_title)
    if metadata.title != observed_title:
        return ArticleValidation(False, "URL 标题与 PC 微信观察不一致", metadata)

    allowed_names = {_normalize_text(name).casefold() for name in expected_account_names}
    if metadata.account_name.casefold() not in allowed_names:
        return ArticleValidation(False, "URL 公众号与目标账号不一致", metadata)

    return ArticleValidation(True, "URL 域名、标题和公众号均匹配", metadata)


def fetch_wechat_article_metadata(
    url: str,
    *,
    timeout_seconds: float = 20.0,
) -> WeChatArticleMetadata:
    """读取公开文章页并立即丢弃正文，只保留校验元数据。

    这里不记录 URL，也不把页面交给模型。限制响应大小可以避免异常页面
    无限占用内存；登录、验证码和风控页面会因缺少文章字段而明确失败。
    """

    if not is_wechat_article_url(url):
        raise ArticlePageError("不是微信官方文章链接")

    request = Request(
        url.strip(),
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 Chrome/138 Safari/537.36"
            )
        },
    )

    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            final_url = response.geturl()
            if not is_wechat_article_url(final_url):
                raise ArticlePageError("文章链接跳转到了非微信域名")

            body = response.read(MAX_PAGE_BYTES + 1)
            if len(body) > MAX_PAGE_BYTES:
                raise ArticlePageError("公开文章页超过允许大小")

            charset = response.headers.get_content_charset() or "utf-8"
    except (HTTPError, URLError, TimeoutError) as error:
        raise ArticlePageError("公开文章页读取失败，需要人工重试") from error

    return parse_wechat_article_page(body.decode(charset, errors="replace"))
