"""废弃方案：固定目标公众号身份表。

该模块属于旧的 10 账号白名单 POC，只为历史复盘和旧测试保留。当前
Discovery 扫描全部已关注账号，不得导入或调用本模块。
"""

from dataclasses import dataclass
import json
from pathlib import Path


ALLOWED_OBJECT_TYPES = {"official_account", "service_account"}


@dataclass(frozen=True)
class TargetAccount:
    """一个已经人工确认的目标公众号身份。"""

    canonical_name: str
    display_names: tuple[str, ...]
    wechat_id: str


class AccountRegistry:
    """从不含密钥的配置文件加载并匹配目标公众号。"""

    def __init__(self, accounts: tuple[TargetAccount, ...]) -> None:
        self.accounts = accounts
        self._by_wechat_id = {account.wechat_id.casefold(): account for account in accounts}

        if len(self._by_wechat_id) != len(accounts):
            raise ValueError("目标公众号配置中存在重复微信号")

        self._by_display_name: dict[str, TargetAccount] = {}
        for account in accounts:
            for display_name in account.display_names:
                key = display_name.strip().casefold()
                existing = self._by_display_name.get(key)
                if existing and existing != account:
                    raise ValueError(f"显示名称存在歧义：{display_name}")
                self._by_display_name[key] = account

    @classmethod
    def from_file(cls, path: str | Path) -> "AccountRegistry":
        """读取目标账号配置，并在启动时检查必要字段。"""

        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        accounts = tuple(
            TargetAccount(
                canonical_name=item["canonical_name"].strip(),
                display_names=tuple(name.strip() for name in item["display_names"]),
                wechat_id=item["wechat_id"].strip(),
            )
            for item in payload["target_accounts"]
        )

        if not accounts:
            raise ValueError("目标公众号配置不能为空")
        if any(
            not account.canonical_name or not account.display_names or not account.wechat_id
            for account in accounts
        ):
            raise ValueError("目标公众号配置存在空字段")

        return cls(accounts)

    def match(
        self,
        *,
        display_name: str,
        object_type: str,
        wechat_id: str = "",
    ) -> TargetAccount | None:
        """匹配公众号；群聊、联系人和无关公众号一律返回 None。

        当调用方提供微信号时，微信号是最终依据。这样即使出现同名群聊
        或同名公众号，也不会因为名称相同而进入候选文章流程。
        """

        if object_type not in ALLOWED_OBJECT_TYPES:
            return None

        normalized_wechat_id = wechat_id.strip().casefold()
        if normalized_wechat_id:
            return self._by_wechat_id.get(normalized_wechat_id)

        return self._by_display_name.get(display_name.strip().casefold())
