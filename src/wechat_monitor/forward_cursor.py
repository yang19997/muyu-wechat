"""通讯录列表的只向前游标。

这个模块不操作微信，只决定一张新截图里哪些账号行尚未处理。把判断写成
纯逻辑后，可以用单元测试覆盖“小窗口只新增一行”和“重叠锚点丢失”等情况。
"""

from dataclasses import dataclass
from typing import Protocol, Sequence, TypeVar


class RowWithKey(Protocol):
    visual_key: str


RowT = TypeVar("RowT", bound=RowWithKey)


class ForwardCursorError(RuntimeError):
    """列表不再满足只向前遍历所需的重叠条件。"""


@dataclass(frozen=True)
class CursorObservation:
    """一次列表观察的判定结果。"""

    new_rows: tuple[RowWithKey, ...]
    matched_anchors: tuple[str, ...]


class ForwardAccountCursor:
    """只处理上一屏重叠锚点之后的新账号行。"""

    def __init__(
        self,
        *,
        processed_keys: Sequence[str] = (),
        key_aliases: dict[str, str] | None = None,
    ) -> None:
        self.processed_keys = set(processed_keys)
        # 同一长名称在选中、未选中或靠近窗口边缘时可能生成不同视觉签名。
        # 一旦资料页读到微信号，这些签名都归一到同一个账号身份。
        self.key_aliases = dict(key_aliases or {})
        self.last_visible_anchors: tuple[str, ...] = ()
        self._awaiting_overlap = False

    def _canonical_key(self, key: str) -> str:
        return self.key_aliases.get(key, key)

    def register_alias(self, *, visual_key: str, account_key: str) -> None:
        if not visual_key or not account_key:
            raise ForwardCursorError("账号行签名和账号身份不能为空")
        self.key_aliases[visual_key] = account_key

    @staticmethod
    def _validate_unique(keys: Sequence[str]) -> None:
        if len(set(keys)) != len(keys):
            raise ForwardCursorError("当前画面出现重复账号行签名，无法安全确定顺序")

    def observe(self, rows: Sequence[RowT]) -> CursorObservation:
        keys = tuple(self._canonical_key(row.visual_key) for row in rows)
        self._validate_unique(keys)

        matched: tuple[str, ...] = ()
        start_index = 0
        if self._awaiting_overlap and self.last_visible_anchors:
            # 优先匹配两个锚点。若 OCR 偶发漏掉其中一行，则允许任意一个
            # 已知锚点单独幸存；仍会检查锚点前是否冒出未处理账号。
            candidates = [self.last_visible_anchors]
            candidates.extend(
                (anchor,) for anchor in reversed(self.last_visible_anchors)
            )
            for candidate in candidates:
                width = len(candidate)
                for index in range(0, len(keys) - width + 1):
                    if keys[index : index + width] == candidate:
                        matched = candidate
                        start_index = index + width
                        break
                if matched:
                    break

            if not matched:
                raise ForwardCursorError("滚动后没有找到上一屏账号重叠锚点")

            self._awaiting_overlap = False

        # OCR 可能在上一帧漏掉一行、下一帧又恢复。此时未处理行会出现在
        # 幸存锚点之前；优先补处理这条当前可见行，比把它静默跳过或误判
        # 为列表乱序更安全。已完成账号仍由 canonical key 去重。
        recovered_before_anchor = tuple(
            row
            for row in rows[:start_index]
            if self._canonical_key(row.visual_key) not in self.processed_keys
        )
        forward_rows = tuple(
            row
            for row in rows[start_index:]
            if self._canonical_key(row.visual_key) not in self.processed_keys
        )
        new_rows = recovered_before_anchor + forward_rows
        return CursorObservation(new_rows=new_rows, matched_anchors=matched)

    def mark_processed(self, key: str) -> None:
        if not key:
            raise ForwardCursorError("账号行签名不能为空")
        self.processed_keys.add(self._canonical_key(key))

    def prepare_scroll(self, rows: Sequence[RowT]) -> tuple[str, ...]:
        """在滚动前保存最后两个已处理账号作为下一屏锚点。"""

        keys = tuple(self._canonical_key(row.visual_key) for row in rows)
        self._validate_unique(keys)
        unprocessed = [key for key in keys if key not in self.processed_keys]
        if unprocessed:
            raise ForwardCursorError("当前画面仍有未处理账号，不能提前滚动")
        self.last_visible_anchors = keys[-2:]
        if not self.last_visible_anchors:
            raise ForwardCursorError("当前画面没有可用的账号重叠锚点")
        self._awaiting_overlap = True
        return self.last_visible_anchors
