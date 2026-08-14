"""用本地视觉识别新版 PC 微信文章页的“更多 / 复制链接”菜单。"""

from dataclasses import dataclass
from typing import Protocol

import cv2
import numpy as np
from PIL import Image

from .screen_reader import TextBox


class ArticleMenuReadError(RuntimeError):
    """当前截图不能唯一定位文章菜单动作。"""


class OcrEngine(Protocol):
    def __call__(self, image: np.ndarray): ...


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


def _normalize(value: str) -> str:
    return "".join(value.split())


@dataclass(frozen=True)
class VisualPoint:
    x: int
    y: int


class ArticleMenuScreenReader:
    """只读取当前截图的菜单图标和菜单文案，绝不记忆历史坐标。"""

    def __init__(self, ocr_engine: OcrEngine) -> None:
        self.ocr_engine = ocr_engine

    @staticmethod
    def find_more_point(image: Image.Image) -> VisualPoint:
        """定位文章标签栏右侧横向的三个小圆点。"""

        pixels = np.asarray(image.convert("L"))
        # 文章外壳的三点菜单位于当前窗口上方。只在右半边寻找，排除正文和
        # 左侧标签文字；阈值保留抗锯齿后的深灰像素，不依赖固定屏幕坐标。
        height = max(1, image.height * 16 // 100)
        left = image.width * 52 // 100
        region = (pixels[:height, left:] < 185).astype(np.uint8)
        count, _labels, stats, centroids = cv2.connectedComponentsWithStats(region, 8)
        dots: list[tuple[float, float, int, int]] = []
        for index in range(1, count):
            x, y, width, component_height, area = stats[index]
            if (
                1 <= width <= 10
                and 1 <= component_height <= 10
                and 2 <= area <= 70
                and abs(width - component_height) <= 4
            ):
                center_x, center_y = centroids[index]
                dots.append((center_x + left, center_y, width, component_height))

        candidates: list[VisualPoint] = []
        for first_index in range(len(dots)):
            first = dots[first_index]
            for second_index in range(first_index + 1, len(dots)):
                second = dots[second_index]
                for third_index in range(second_index + 1, len(dots)):
                    third = dots[third_index]
                    triple = sorted((first, second, third), key=lambda dot: dot[0])
                    xs = [dot[0] for dot in triple]
                    ys = [dot[1] for dot in triple]
                    gaps = (xs[1] - xs[0], xs[2] - xs[1])
                    if (
                        max(ys) - min(ys) <= 3
                        and 2 <= gaps[0] <= 12
                        and 2 <= gaps[1] <= 12
                        and abs(gaps[0] - gaps[1]) <= 3
                    ):
                        candidates.append(
                            VisualPoint(
                                x=int(round(sum(xs) / 3)),
                                y=int(round(sum(ys) / 3)),
                            )
                        )

        unique = {(point.x, point.y) for point in candidates}
        if len(unique) != 1:
            raise ArticleMenuReadError(
                f"没有唯一识别到文章右上“更多”图标，实际 {len(unique)} 个"
            )
        x, y = next(iter(unique))
        return VisualPoint(x=x, y=y)

    def find_copy_link_point(self, image: Image.Image) -> VisualPoint:
        result, _elapsed = self.ocr_engine(np.asarray(image.convert("RGB")))
        candidates = [
            box
            for box in (_box_from_ocr(item) for item in (result or []))
            if box.confidence >= 0.70 and _normalize(box.text) == "复制链接"
        ]
        if len(candidates) != 1:
            raise ArticleMenuReadError(
                f"没有唯一识别到“复制链接”菜单项，实际 {len(candidates)} 个"
            )
        box = candidates[0]
        return VisualPoint(x=box.center_x, y=box.center_y)
