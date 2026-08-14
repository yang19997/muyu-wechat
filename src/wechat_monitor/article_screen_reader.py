"""用本地 OCR 补足新版 PC 微信文章页顶部的可见字段。"""

from dataclasses import dataclass
import re
from typing import Protocol

import numpy as np
from PIL import Image

from .screen_reader import TextBox


PUBLISHED_AT_SEARCH = re.compile(
    r"(?P<year>20\d{2})\s*年\s*(?P<month>\d{1,2})\s*月\s*"
    r"(?P<day>\d{1,2})\s*日\s*(?P<hour>\d{1,2})\s*:\s*(?P<minute>\d{2})"
)


class ArticleScreenReadError(RuntimeError):
    """当前截图不能可靠确认文章顶部字段。"""


class OcrEngine(Protocol):
    def __call__(self, image: np.ndarray): ...


@dataclass(frozen=True)
class ArticleHeader:
    title: str
    account_name: str
    published_at: str


def _normalize(value: str) -> str:
    return "".join(value.replace("\xa0", " ").split())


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


class ArticleScreenReader:
    """读取文章顶部；发布时间必需，标题只作记录和交叉检查。"""

    def __init__(self, ocr_engine: OcrEngine) -> None:
        self.ocr_engine = ocr_engine

    @staticmethod
    def _header_crop(image: Image.Image) -> Image.Image:
        # 标题、公众号和发布时间都在现场文章页的顶部；正文不能参与身份判断。
        bottom = min(image.height, max(220, image.height * 38 // 100))
        return image.crop((0, 0, image.width, bottom))

    @staticmethod
    def _published_at(boxes: list[TextBox]) -> tuple[str, TextBox]:
        """返回发布时间和其所在行，标题只能从这行的上方读取。"""

        for box in sorted(boxes, key=lambda current: (current.top, current.left)):
            if box.confidence < 0.55:
                continue
            match = PUBLISHED_AT_SEARCH.search(box.text)
            if match is None:
                continue
            return (
            f"{match.group('year')}年{int(match.group('month'))}月"
                f"{int(match.group('day'))}日 {int(match.group('hour'))}:{match.group('minute')}",
                box,
            )
        raise ArticleScreenReadError("文章顶部 OCR 未识别到完整发布时间")

    @staticmethod
    def _title_above_metadata(
        boxes: list[TextBox],
        *,
        metadata_box: TextBox,
        image_height: int,
    ) -> str:
        content_top = max(40, image_height * 5 // 100)
        title_boxes = [
            box
            for box in boxes
            if box.confidence >= 0.60
            and box.top >= content_top
            and box.bottom <= metadata_box.top
        ]
        title = " ".join(
            box.text for box in sorted(title_boxes, key=lambda box: (box.top, box.left))
        ).strip()
        if not title:
            raise ArticleScreenReadError("文章顶部 OCR 未识别到标题")
        return title

    def read(
        self,
        image: Image.Image,
        *,
        title: str,
        expected_account_name: str,
    ) -> ArticleHeader:
        normalized_title = " ".join(title.split())
        expected_account = _normalize(expected_account_name)
        if not expected_account:
            raise ArticleScreenReadError("已选公众号名称为空")

        result, _elapsed = self.ocr_engine(
            np.asarray(self._header_crop(image).convert("RGB"))
        )
        boxes = [_box_from_ocr(item) for item in (result or [])]
        published_at, metadata_box = self._published_at(boxes)
        # 文章是从已确认的公众号历史页点击得到的。正文或标题可能反复出现
        # 公众号名，不能把这种词命中误当作来源校验；标题读不到也不能阻断 URL。
        ocr_title = ""
        try:
            ocr_title = self._title_above_metadata(
                boxes,
                metadata_box=metadata_box,
                image_height=image.height,
            )
        except ArticleScreenReadError:
            pass

        return ArticleHeader(
            title=normalized_title or ocr_title,
            account_name=expected_account_name,
            published_at=published_at,
        )
