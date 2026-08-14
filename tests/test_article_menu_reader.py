import unittest

import numpy as np
from PIL import Image, ImageDraw

from src.wechat_monitor.article_menu_reader import (
    ArticleMenuReadError,
    ArticleMenuScreenReader,
)


def ocr_item(left, top, right, bottom, text, confidence=0.99):
    return [
        [[left, top], [right, top], [right, bottom], [left, bottom]],
        text,
        confidence,
    ]


class FakeOcr:
    def __init__(self, items):
        self.items = items

    def __call__(self, _image: np.ndarray):
        return self.items, [0.0, 0.0, 0.0]


class ArticleMenuScreenReaderTests(unittest.TestCase):
    def test_finds_three_dot_more_icon_from_current_image_structure(self) -> None:
        image = Image.new("RGB", (800, 600), "white")
        draw = ImageDraw.Draw(image)
        for x in (640, 646, 652):
            draw.ellipse((x, 18, x + 4, 22), fill="#333333")

        point = ArticleMenuScreenReader(FakeOcr([])).find_more_point(image)

        self.assertEqual(point.x, 648)
        self.assertEqual(point.y, 20)

    def test_rejects_ambiguous_three_dot_groups(self) -> None:
        image = Image.new("RGB", (800, 600), "white")
        draw = ImageDraw.Draw(image)
        for start in (560, 640):
            for x in (start, start + 6, start + 12):
                draw.ellipse((x, 18, x + 4, 22), fill="#333333")

        with self.assertRaisesRegex(ArticleMenuReadError, "没有唯一"):
            ArticleMenuScreenReader(FakeOcr([])).find_more_point(image)

    def test_finds_copy_link_text_box_after_menu_is_open(self) -> None:
        reader = ArticleMenuScreenReader(
            FakeOcr([ocr_item(530, 80, 610, 104, "复制链接")])
        )

        point = reader.find_copy_link_point(Image.new("RGB", (800, 600), "white"))

        self.assertEqual((point.x, point.y), (570, 92))
