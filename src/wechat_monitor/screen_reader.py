"""读取 PC 微信通讯录截图中的账号数量和可见账号行。"""

from dataclasses import dataclass
import hashlib
import re
from typing import Protocol

import cv2
import numpy as np
from PIL import Image


class ScreenReadError(RuntimeError):
    """当前截图不足以安全判断微信通讯录状态。"""


@dataclass(frozen=True)
class TextBox:
    text: str
    confidence: float
    left: int
    top: int
    right: int
    bottom: int

    @property
    def center_x(self) -> int:
        return (self.left + self.right) // 2

    @property
    def center_y(self) -> int:
        return (self.top + self.bottom) // 2


@dataclass(frozen=True)
class VisibleAccountRow:
    display_name: str
    center_x: int
    center_y: int
    visual_key: str
    confidence: float


@dataclass(frozen=True)
class ContactsProbe:
    expected_account_count: int
    owner_profile_hash: str
    visible_accounts: tuple[VisibleAccountRow, ...]
    section_title: TextBox


@dataclass(frozen=True)
class SelectedAccountProfile:
    display_name: str
    wechat_id: str
    history_button_x: int
    history_button_y: int


class OcrEngine(Protocol):
    def __call__(self, image: np.ndarray): ...


def _normalize_text(value: str) -> str:
    return "".join(value.split())


def _box_from_ocr(item: list) -> TextBox:
    points, text, confidence = item
    xs = [int(round(point[0])) for point in points]
    ys = [int(round(point[1])) for point in points]
    return TextBox(
        text=str(text).strip(),
        confidence=float(confidence),
        left=min(xs),
        top=min(ys),
        right=max(xs),
        bottom=max(ys),
    )


def _difference_hash(image: Image.Image) -> str:
    """生成对缩放和轻微颜色变化不敏感的局部图像指纹。"""

    gray = image.convert("L").resize((17, 16))
    pixels = np.asarray(gray, dtype=np.int16)
    bits = pixels[:, 1:] > pixels[:, :-1]
    packed = np.packbits(bits.astype(np.uint8)).tobytes()
    return hashlib.sha256(packed).hexdigest()


class ContactsScreenReader:
    """只分析公众号通讯录左侧区域，不读取聊天或文章正文。"""

    def __init__(self, ocr_engine: OcrEngine) -> None:
        self.ocr_engine = ocr_engine

    def _read_text(self, image: Image.Image) -> list[TextBox]:
        result, _elapsed = self.ocr_engine(np.asarray(image.convert("RGB")))
        return [_box_from_ocr(item) for item in (result or [])]

    @staticmethod
    def _find_section_header(text_boxes: list[TextBox]) -> TextBox:
        section_candidates = [
            box
            for box in text_boxes
            if "公众号" in _normalize_text(box.text)
            and "服务号" in _normalize_text(box.text)
            and box.confidence >= 0.75
        ]
        if not section_candidates:
            public_parts = [
                box
                for box in text_boxes
                if "公众号" in _normalize_text(box.text) and box.confidence >= 0.75
            ]
            service_parts = [
                box
                for box in text_boxes
                if "服务号" in _normalize_text(box.text) and box.confidence >= 0.75
            ]
            for public_part in public_parts:
                for service_part in service_parts:
                    horizontal_gap = service_part.left - public_part.right
                    if (
                        abs(public_part.center_y - service_part.center_y) <= 10
                        and -20 <= horizontal_gap <= 60
                    ):
                        # RapidOCR 在现场会把“V公众号、服务号”拆成两个框。
                        # 合并后仍要求候选唯一，避免用模糊关键词猜测点击位置。
                        section_candidates.append(
                            TextBox(
                                text=f"{public_part.text}{service_part.text}",
                                confidence=min(
                                    public_part.confidence,
                                    service_part.confidence,
                                ),
                                left=min(public_part.left, service_part.left),
                                top=min(public_part.top, service_part.top),
                                right=max(public_part.right, service_part.right),
                                bottom=max(public_part.bottom, service_part.bottom),
                            )
                        )
        if len(section_candidates) != 1:
            raise ScreenReadError("没有唯一识别到“公众号、服务号”标题")
        return section_candidates[0]

    def read_section_header(self, image: Image.Image) -> TextBox:
        """列表折叠时只定位标题，不能要求画面里同时存在账号行。"""

        return self._find_section_header(self._read_text(image))

    def is_at_contacts_top(self, image: Image.Image) -> bool:
        """用顶部专属的“通讯录管理”判断列表是否真正回到开头。"""

        text_boxes = self._read_text(image)
        if any(
            _normalize_text(box.text) == "通讯录管理" and box.confidence >= 0.75
            for box in text_boxes
        ):
            return True

        # Recent PC WeChat builds do not always expose the management marker.
        # At the top of this alphabetically grouped list, the first visible
        # group marker is A, immediately below the public-account header.
        # Restrict the fallback to the marker column and header-adjacent area
        # so an A inside an account name cannot be mistaken for the top.
        try:
            section = self._find_section_header(text_boxes)
        except ScreenReadError:
            return False
        return any(
            _normalize_text(box.text).casefold() == "a"
            and box.confidence >= 0.70
            and box.left <= section.left + 24
            and section.bottom <= box.center_y <= section.bottom + 70
            for box in text_boxes
        )

    def analyze(
        self,
        image: Image.Image,
        *,
        expected_account_count: int | None = None,
    ) -> ContactsProbe:
        text_boxes = self._read_text(image)
        section = self._find_section_header(text_boxes)

        count_candidates = [
            box
            for box in text_boxes
            if re.fullmatch(r"\d{1,4}", _normalize_text(box.text))
            and box.left >= section.right
            and abs(box.center_y - section.center_y) <= 20
            # 全屏时微信把数量靠近左侧栏右边缘，和标题的实际距离会随
            # 窗口宽度增大。仍限制在标题同一水平带和左侧栏内，不能再把
            # 140 像素当作固定布局。937 像素宽的专用号窗口实测差值为
            # 166；保留 180 像素的最小容差，仍受同一水平带约束。
            and box.left - section.right <= max(180, image.width // 6)
        ]
        if len(count_candidates) == 1:
            observed_account_count = int(_normalize_text(count_candidates[0].text))
        elif not count_candidates and expected_account_count is not None:
            # 滚动后右侧滚动条可能遮住顶部总数。总数只在启动顶部读取一次，
            # 后续画面缺失时使用该基线；若画面重新读到数字，调用方仍会比较变化。
            observed_account_count = expected_account_count
        else:
            raise ScreenReadError("没有唯一识别到当前通讯录账号数量")

        # 名称列相对“公众号、服务号”标题的位置稳定；不用固定屏幕坐标，
        # 这样窗口宽度变化后仍能排除 A/C/G 等靠左的分组标题。
        name_left = section.left + 40
        list_right = min(image.width * 47 // 100, section.right + 170)
        # 吸顶标题下方保留安全边距，避免把上一屏只剩几个字的顶部残行当账号。
        first_row_y = section.bottom + 28
        ignored_labels = {"通讯录管理", "搜索", "查看历史消息"}
        name_boxes = [
            box
            for box in text_boxes
            if box.confidence >= 0.55
            and name_left <= box.left < list_right
            and box.center_y >= first_row_y
            and box.bottom <= image.height - 20
            and _normalize_text(box.text) not in ignored_labels
            and len(_normalize_text(box.text)) >= 2
            and not _normalize_text(box.text).isdigit()
        ]

        # 选中行过长时微信会在左栏显示省略号，但右侧资料页仍显示完整名称。
        # 只替换与右侧名称最长前缀匹配的那一行，避免把较短的同前缀账号替换掉。
        selected_profile_name = ""
        profile_name_candidates: list[TextBox] = []
        wechat_id_boxes = [box for box in text_boxes if "微信号" in box.text]
        for wechat_id_box in wechat_id_boxes:
            profile_name_candidates.extend(
                box
                for box in text_boxes
                if box.left >= image.width * 45 // 100
                and box.bottom <= wechat_id_box.top + 3
                and 0 <= wechat_id_box.top - box.bottom <= 70
                and len(_normalize_text(box.text)) >= 2
                and "微信号" not in box.text
            )
        if profile_name_candidates:
            selected_profile_name = max(
                profile_name_candidates,
                key=lambda box: (box.confidence, len(_normalize_text(box.text))),
            ).text.strip()

        selected_row_box: TextBox | None = None
        if selected_profile_name:
            normalized_profile_name = _normalize_text(selected_profile_name).casefold()
            matching_rows = [
                box
                for box in name_boxes
                if (
                    (row_name := _normalize_text(box.text).casefold().rstrip(".…"))
                    and (
                        normalized_profile_name.startswith(row_name)
                        or row_name.startswith(normalized_profile_name)
                    )
                )
            ]
            if matching_rows:
                selected_row_box = max(
                    matching_rows,
                    key=lambda box: len(
                        _normalize_text(box.text).casefold().rstrip(".…")
                    ),
                )

        rows: list[VisibleAccountRow] = []
        name_occurrences: dict[str, int] = {}
        for box in sorted(name_boxes, key=lambda item: item.center_y):
            # OCR 偶尔会把同一行拆成两段。纵向中心过近时保留置信度更高者。
            if rows and abs(rows[-1].center_y - box.center_y) <= 8:
                if box.confidence <= rows[-1].confidence:
                    continue
                rows.pop()

            # 真实头像可能含透明区域，选中行的绿色背景会穿透头像内部，因此头像
            # 不能作为跨点击稳定锚点。显示名称只用于单轮界面游标，点击后的真正
            # 身份仍以微信号为准；同屏同名用顺序号区分，最终账号总数防止静默漏项。
            effective_name = (
                selected_profile_name if box is selected_row_box else box.text.strip()
            )
            normalized_name = _normalize_text(effective_name).casefold()
            occurrence = name_occurrences.get(normalized_name, 0) + 1
            name_occurrences[normalized_name] = occurrence
            stable_material = f"{normalized_name}:{occurrence}"
            visual_key = hashlib.sha256(stable_material.encode("utf-8")).hexdigest()
            rows.append(
                VisibleAccountRow(
                    display_name=effective_name,
                    center_x=section.left + 80,
                    center_y=box.center_y,
                    visual_key=visual_key,
                    confidence=box.confidence,
                )
            )

        if not rows:
            raise ScreenReadError("当前可见区域没有识别到账号行")

        # 左上角头像属于当前登录微信账号。头像在微信主窗口侧栏中的位置固定，
        # 不能再用 section.left 推导：OCR 有时会把展开箭头识别进标题框，
        # 造成同一账号的裁剪区域横向漂移，进而让断点被误判为换号。
        profile_center_x = int(round(image.width * 0.053))
        # 标题在列表顶部时位于“通讯录管理”下方，滚动后会吸顶，纵坐标会改变；
        # 当前微信头像始终位于左上角固定侧栏，不能再由标题纵坐标推导。
        profile_center_y = int(round(image.height * 0.085))
        profile_crop = image.crop(
            (
                max(0, profile_center_x - 20),
                max(0, profile_center_y - 20),
                min(image.width, profile_center_x + 20),
                min(image.height, profile_center_y + 20),
            )
        )
        owner_profile_hash = _difference_hash(profile_crop)

        return ContactsProbe(
            expected_account_count=observed_account_count,
            owner_profile_hash=owner_profile_hash,
            visible_accounts=tuple(rows),
            section_title=section,
        )

    def read_selected_profile(self, image: Image.Image) -> SelectedAccountProfile:
        """读取右侧资料页；没有微信号时不允许靠名称猜测身份。"""

        text_boxes = self._read_text(image)
        button_candidates = [
            box
            for box in text_boxes
            if _normalize_text(box.text) == "查看历史消息" and box.confidence >= 0.75
        ]
        if len(button_candidates) != 1:
            raise ScreenReadError("没有唯一识别到“查看历史消息”按钮")
        history_button = button_candidates[0]

        wechat_candidates: list[tuple[TextBox, str]] = []
        for box in text_boxes:
            match = re.search(r"微信号[:：]\s*(\S+)", box.text)
            if match:
                wechat_candidates.append((box, match.group(1).strip()))
        if len(wechat_candidates) != 1:
            raise ScreenReadError("没有唯一识别到当前公众号微信号")
        wechat_box, wechat_id = wechat_candidates[0]

        name_candidates = [
            box
            for box in text_boxes
            if box.left >= max(image.width * 45 // 100, wechat_box.left - 35)
            and box.bottom <= wechat_box.top + 3
            # 微信当前字体排版中，名称框和“微信号”框偶尔会有 1～3
            # 像素的垂直重叠。它们仍是上下两行，不能因 OCR 边框误差漏掉名称。
            and -3 <= wechat_box.top - box.bottom <= 70
            and len(_normalize_text(box.text)) >= 2
            and "微信号" not in box.text
        ]
        if not name_candidates:
            raise ScreenReadError("没有识别到当前公众号显示名称")
        display_name = min(
            name_candidates,
            key=lambda box: (wechat_box.top - box.bottom, -box.confidence),
        ).text.strip()

        return SelectedAccountProfile(
            display_name=display_name,
            wechat_id=wechat_id,
            history_button_x=history_button.center_x,
            history_button_y=history_button.center_y,
        )
