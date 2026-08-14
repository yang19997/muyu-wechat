"""废弃方案：旧 Hermes 文本拼装原型。

当前项目尚未确认 Hermes 接入方式，本模块不属于活跃主流程。以后进入
Hermes 阶段时必须重新确认输入结构和交接渠道，不能直接恢复本实现。
"""

from collections.abc import Iterable
from datetime import date
from urllib.parse import urlparse

from .models import ArticleObservation


def _is_http_url(value: str) -> bool:
    """只接受 HTTP(S) 链接，避免把本地路径或空值交给 Hermes。"""

    parsed = urlparse(value.strip())
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def build_hermes_payload(
    observations: Iterable[ArticleObservation], *, run_date: str | None = None
) -> str:
    """把候选文章整理成一条可复制给 Hermes 的消息。

    当前阶段先生成文本，不自动发送到飞书；这样可以独立验证格式和内容。
    没有有效 URL 的记录会被跳过，并不会伪造链接。
    """

    report_date = run_date or date.today().isoformat()
    valid_items = [
        item for item in observations if item.url and _is_http_url(item.url)
    ]

    lines = [
        "请处理以下微信公众号文章，只保留与新品、活动、行业资讯、企业动态、产品介绍或技术文章相关的内容。",
        "节日海报、日签、招聘、直播预告、视频号导流、纯视频和重复内容请过滤。",
        f"采集日期：{report_date}",
        "",
    ]

    for index, item in enumerate(valid_items, start=1):
        lines.extend(
            [
                f"{index}. 品牌：{item.brand_name or '待确认'}",
                f"   公众号：{item.account_name}",
                f"   标题：{item.title}",
                f"   发布时间：{item.published_at or '待确认'}",
                f"   文章 URL：{item.url.strip()}",
                "",
            ]
        )

    if not valid_items:
        lines.append("本次没有可提交的有效文章 URL。")

    return "\n".join(lines).rstrip() + "\n"
