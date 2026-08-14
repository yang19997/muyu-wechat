"""从历史消息截图中定位标签、置顶和普通文章卡片。"""

from dataclasses import dataclass
from difflib import SequenceMatcher
import hashlib
import json
import re
from typing import Protocol

import numpy as np
from PIL import Image, ImageFilter, ImageOps

from .screen_reader import TextBox


DATE_LABEL_PATTERN = re.compile(
    r"^(今天|昨天|前天|星期[一二三四五六日天]|\d{1,2}月\d{1,2}日)$"
)
TAB_LABELS = {"全部", "贴图", "文章", "视频号"}
NON_ARTICLE_SECTION_LABELS = {"贴图", "视频号"}


@dataclass(frozen=True)
class HistoryCard:
    section: str
    date_label: str
    ocr_title: str
    click_x: int
    click_y: int
    visual_key: str
    content_signature: str = ""
    thumbnail_hash: str = ""
    anchor_key: str = ""
    card_type: str = "article"


@dataclass(frozen=True)
class HistoryPage:
    cards: tuple[HistoryCard, ...]
    pinned_expand_point: tuple[int, int] | None
    has_loading_label: bool
    visible_date_labels: tuple[str, ...] = ()
    tab_points: tuple[tuple[str, int, int], ...] = ()
    unclassified_texts: tuple[str, ...] = ()
    structure_signature: str = ""

    def tab_point(self, label: str) -> tuple[int, int] | None:
        for current_label, x, y in self.tab_points:
            if current_label == label:
                return x, y
        return None


class OcrEngine(Protocol):
    def __call__(self, image: np.ndarray): ...


def _normalize(value: str) -> str:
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


def _thumbnail_hash(
    image: Image.Image,
    *,
    top: int,
    bottom: int,
) -> str:
    """只取卡片右侧缩略图内部，避免动态背景影响置顶签名。"""

    left = image.width * 70 // 100
    right = image.width * 94 // 100
    safe_top = max(0, top)
    safe_bottom = min(image.height, max(safe_top + 1, bottom))
    crop = image.crop((left, safe_top, right, safe_bottom)).convert("L")
    if float(np.asarray(crop, dtype=np.int16).std()) < 3.0:
        return ""

    # 先拉伸局部明暗、轻度模糊，再降到 8x8 差异哈希。这里仍然使用完全相等
    # 的锚点，所以必须先消除窗口重绘造成的一像素偏移和轻微亮度变化；17x16
    # 的细粒度差异哈希在现场失败截图中仍会把同一缩略图误认成新卡片。
    crop = ImageOps.autocontrast(crop).filter(ImageFilter.GaussianBlur(radius=4.0))
    crop = crop.resize((9, 8), Image.Resampling.LANCZOS)
    pixels = np.asarray(crop, dtype=np.int16)
    bits = pixels[:, 1:] > pixels[:, :-1]
    packed = np.packbits(bits.astype(np.uint8)).tobytes()
    # 保留原始 64 位感知哈希，调用方才能按汉明距离比较；若再做 SHA-256，
    # 即使原始视觉哈希只差 1 位，最终字符串也会看起来完全无关。
    return packed.hex()


def _thumbnail_distance(first: str, second: str) -> int:
    if not first or not second or len(first) != len(second):
        return 10_000
    try:
        return sum(
            (left ^ right).bit_count()
            for left, right in zip(bytes.fromhex(first), bytes.fromhex(second))
        )
    except ValueError:
        return 10_000


def same_card_anchor(first: HistoryCard, second: HistoryCard) -> bool:
    """判断两张截图中的卡片是否是同一篇，容忍轻微渲染和 OCR 波动。"""

    if first.section != second.section or first.date_label != second.date_label:
        return False
    if first.anchor_key and first.anchor_key == second.anchor_key:
        return True

    first_title = _normalize(first.ocr_title).casefold()
    second_title = _normalize(second.ocr_title).casefold()
    title_similarity = SequenceMatcher(None, first_title, second_title).ratio()
    if first.thumbnail_hash and second.thumbnail_hash:
        # 视觉接近与标题接近必须同时满足。这样既能容忍窗口重绘，也不会因为
        # 两篇文章复用默认缩略图就静默漏掉其中一篇。
        title_contains = bool(
            min(len(first_title), len(second_title)) >= 8
            and (first_title in second_title or second_title in first_title)
        )
        return (
            _thumbnail_distance(first.thumbnail_hash, second.thumbnail_hash) <= 2
            and (title_similarity >= 0.82 or title_contains)
        )

    # 没有有效缩略图时只能依赖标题，因此阈值更严格；宁可多开一次并由 URL
    # 去重，也不能把两篇相似标题提前合并。
    return bool(first_title and second_title and title_similarity >= 0.96)


def _content_signature(
    title: str,
    thumbnail_hash: str,
) -> str:
    # 不包含 section/date，便于识别“置顶”和“今天时间线”中的同一张卡片。
    material = f"{_normalize(title)}:{thumbnail_hash}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _visual_key(
    section: str,
    date_label: str,
    ordinal: int,
    click_y: int,
) -> str:
    # OCR 标题和缩略图会轻微变化，不能参与同一卡片的重试键。日期、屏内顺序
    # 和纵向位置槽可以让相似标题保持独立，同时避免同一卡片无限重试。
    y_slot = click_y // 12
    material = f"{section}:{date_label}:{ordinal}:{y_slot}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _title_from_range(
    boxes: list[TextBox],
    *,
    top: int,
    bottom: int,
    image_width: int,
) -> tuple[str, int, int] | None:
    content_left = image_width * 18 // 100
    content_right = image_width * 72 // 100
    ignored_exact = TAB_LABELS | {"置顶", "已关注", "私信"}
    candidates = [
        box
        for box in boxes
        if box.confidence >= 0.55
        and content_left <= box.left < content_right
        and top <= box.center_y < bottom
        and not _normalize(box.text).startswith("阅读")
        and not DATE_LABEL_PATTERN.fullmatch(_normalize(box.text))
        and _normalize(box.text) not in ignored_exact
        and not re.fullmatch(r"\d+个内容", _normalize(box.text))
        and len(_normalize(box.text)) >= 2
    ]
    if not candidates:
        return None
    ordered = sorted(candidates, key=lambda box: (box.top, box.left))
    title = "".join(box.text.strip() for box in ordered)
    return title, ordered[0].center_x, ordered[0].center_y


def _cards_from_range(
    *,
    image: Image.Image,
    boxes: list[TextBox],
    section: str,
    date_label: str,
    top: int,
    bottom: int,
) -> list[HistoryCard]:
    """用每个阅读统计框切分卡片，而不是把整个日期误当成一篇文章。"""

    stats_boxes = sorted(
        [
            box
            for box in boxes
            if top < box.top < bottom and _normalize(box.text).startswith("阅读")
        ],
        key=lambda box: box.top,
    )
    cards: list[HistoryCard] = []
    # “全部”页中的贴图以左右双列卡片显示；普通文章则是一张占满
    # 内容区域的横向卡片。贴图同样会显示“阅读/赞”，不能只因有这行
    # 文字就当作文章。这里仅用同一水平线上的两个统计框识别该已现场
    # 确认的双列结构，并把它保留为可审计的 sticker 卡片交给上层跳过。
    sticker_stat_indexes = {
        index
        for index, stats in enumerate(stats_boxes)
        if any(
            other_index != index
            and abs(stats.center_y - other.center_y) <= 24
            and abs(stats.center_x - other.center_x) >= image.width // 5
            for other_index, other in enumerate(stats_boxes)
        )
    }
    segment_top = top
    anchor_occurrences: dict[str, int] = {}
    for ordinal, stats in enumerate(stats_boxes, start=1):
        # 卡片标题不会无限向上延伸。这个上限可避免日期标题滚出画面后，
        # 把账号简介或标签文字拼进第一张卡片标题。
        title_top = max(segment_top, stats.top - 180)
        title = _title_from_range(
            boxes,
            top=title_top,
            bottom=stats.top,
            image_width=image.width,
        )
        if title:
            title_text, click_x, click_y = title
            thumbnail = _thumbnail_hash(
                image,
                top=title_top,
                bottom=stats.bottom + 4,
            )
            content_key = _content_signature(title_text, thumbnail)
            anchor_material = thumbnail or _normalize(title_text)
            anchor_occurrence = anchor_occurrences.get(anchor_material, 0) + 1
            anchor_occurrences[anchor_material] = anchor_occurrence
            anchor_key = hashlib.sha256(
                (
                    f"{section}:{date_label}:{anchor_material}:"
                    f"{anchor_occurrence}"
                ).encode("utf-8")
            ).hexdigest()
            cards.append(
                HistoryCard(
                    section=section,
                    date_label=date_label,
                    ocr_title=title_text,
                    click_x=click_x,
                    click_y=click_y,
                    visual_key=_visual_key(
                        section,
                        date_label,
                        ordinal,
                        click_y,
                    ),
                    content_signature=content_key,
                    thumbnail_hash=thumbnail,
                    anchor_key=anchor_key,
                    card_type=(
                        "sticker"
                        if ordinal - 1 in sticker_stat_indexes
                        else "article"
                    ),
                )
            )
        segment_top = stats.bottom + 3
    return cards


def _timeline_content_bottom(
    boxes: list[TextBox],
    *,
    top: int,
    bottom: int,
) -> int:
    """Stop a date group before its lower sticker/video sections.

    The All view can show a normal article followed by sticker or video cards
    under the same date.  They are not article candidates even when their OCR
    happens to contain a reading-count-like label.
    """

    section_tops = [
        box.top
        for box in boxes
        if top < box.top < bottom
        and _normalize(box.text) in NON_ARTICLE_SECTION_LABELS
    ]
    return min(section_tops, default=bottom)


class HistoryScreenReader:
    """只保留标签、日期、标题和点击位置，不保存历史页暴露的正文。"""

    def __init__(self, ocr_engine: OcrEngine) -> None:
        self.ocr_engine = ocr_engine

    def analyze(
        self,
        image: Image.Image,
        *,
        inherited_date_label: str = "",
    ) -> HistoryPage:
        result, _elapsed = self.ocr_engine(np.asarray(image.convert("RGB")))
        boxes = [_box_from_ocr(item) for item in (result or [])]
        boxes = [box for box in boxes if box.confidence >= 0.50]
        has_loading = any("正在加载" in _normalize(box.text) for box in boxes)

        tab_points = tuple(
            (normalized, box.center_x, box.center_y)
            for box in sorted(boxes, key=lambda item: item.left)
            if (normalized := _normalize(box.text)) in TAB_LABELS
        )
        pinned_labels = [box for box in boxes if _normalize(box.text) == "置顶"]
        pinned_label = min(pinned_labels, key=lambda box: box.top) if pinned_labels else None
        date_boxes = sorted(
            [box for box in boxes if DATE_LABEL_PATTERN.fullmatch(_normalize(box.text))],
            key=lambda box: box.top,
        )

        expand_point = None
        if pinned_label is not None:
            collapsed = [
                box
                for box in boxes
                if re.fullmatch(r"\d+个内容", _normalize(box.text))
                and pinned_label.bottom < box.center_y
                and box.center_y - pinned_label.bottom < 100
            ]
            if len(collapsed) == 1:
                expand_point = (collapsed[0].center_x, collapsed[0].center_y)

        cards: list[HistoryCard] = []
        if pinned_label is not None and expand_point is None:
            pinned_bottom = date_boxes[0].top if date_boxes else image.height
            cards.extend(
                _cards_from_range(
                    image=image,
                    boxes=boxes,
                    section="pinned",
                    date_label="",
                    top=pinned_label.bottom + 3,
                    bottom=pinned_bottom,
                )
            )

        # 日期标题滚出画面后，画面顶部的重叠卡片继承上一张截图的活动日期。
        # 微信滚动时标签栏可能固定在顶部，所以不能再用“没有标签栏”作为唯一
        # 条件。若下一段明确显示“昨天”等新日期，其上方卡片一定仍属于活动日期。
        first_visible_date = _normalize(date_boxes[0].text) if date_boxes else ""
        has_explicit_next_date = bool(
            inherited_date_label
            and first_visible_date
            and first_visible_date != inherited_date_label
        )
        if (
            inherited_date_label
            and pinned_label is None
            and (not tab_points or has_explicit_next_date)
        ):
            leading_top = (
                max(y for _label, _x, y in tab_points) + 12 if tab_points else 0
            )
            leading_bottom = _timeline_content_bottom(
                boxes,
                top=leading_top,
                bottom=date_boxes[0].top if date_boxes else image.height,
            )
            cards.extend(
                _cards_from_range(
                    image=image,
                    boxes=boxes,
                    section="timeline",
                    date_label=inherited_date_label,
                    top=leading_top,
                    bottom=leading_bottom,
                )
            )

        for index, date_box in enumerate(date_boxes):
            next_date_top = (
                date_boxes[index + 1].top if index + 1 < len(date_boxes) else image.height
            )
            timeline_bottom = _timeline_content_bottom(
                boxes,
                top=date_box.bottom + 2,
                bottom=next_date_top,
            )
            cards.extend(
                _cards_from_range(
                    image=image,
                    boxes=boxes,
                    section="timeline",
                    date_label=_normalize(date_box.text),
                    top=date_box.bottom + 2,
                    bottom=timeline_bottom,
                )
            )

        visible_dates = tuple(_normalize(box.text) for box in date_boxes)
        stable_material = {
            "loading": has_loading,
            "tabs": [label for label, _x, _y in tab_points],
            "dates": list(visible_dates),
            "pinned": "collapsed" if expand_point else bool(pinned_label),
            # 稳定判断故意不包含缩略图和屏幕坐标，动态图片不会制造假超时。
            "cards": [
                [card.section, card.date_label, _normalize(card.ocr_title)]
                for card in cards
            ],
        }
        structure_signature = hashlib.sha256(
            json.dumps(
                stable_material,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()

        return HistoryPage(
            cards=tuple(cards),
            pinned_expand_point=expand_point,
            has_loading_label=has_loading,
            visible_date_labels=visible_dates,
            tab_points=tab_points,
            structure_signature=structure_signature,
        )
