"""废弃方案使用的旧观察数据结构。

当前 Discovery 使用 ``discovery_runner.py`` 中的账号与文章结果结构。本
模块仅供旧过滤/Hermes 原型及其回归测试使用。
"""

from dataclasses import dataclass


MAX_SOURCE_LABEL_TEXT_LENGTH = 500


@dataclass(frozen=True)
class ArticleObservation:
    """一次从 PC 微信消息入口看到的文章记录。

    这条记录保存“看到了什么”，不等同于已经成功抓取正文。
    因此即使文章被过滤，也应先保存标题和过滤原因，便于后续复盘。
    """

    account_name: str
    title: str
    brand_name: str = ""
    url: str = ""
    published_at: str = ""
    discovered_at: str = ""
    account_type: str = ""
    card_type: str = ""
    source_label_text: str = ""

    def __post_init__(self) -> None:
        """阻止发现层意外保存整篇文章。

        微信历史列表有时会把展开后的长正文暴露给辅助功能。发现阶段只需要
        少量界面标签用于排错，因此超过上限时明确失败，不能悄悄存下全文。
        """

        if len(self.source_label_text) > MAX_SOURCE_LABEL_TEXT_LENGTH:
            raise ValueError("来源界面文本过长，发现阶段不得保存文章正文")
