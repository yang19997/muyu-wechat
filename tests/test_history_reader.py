import unittest

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance

from src.wechat_monitor.history_reader import (
    HistoryCard,
    HistoryScreenReader,
    same_card_anchor,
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


class HistoryScreenReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.image = Image.new("RGB", (600, 800), "white")

    def test_collapsed_pinned_section_returns_expand_point(self) -> None:
        reader = HistoryScreenReader(
            FakeOcr(
                [
                    ocr_item(113, 344, 147, 363, "置顶"),
                    ocr_item(125, 385, 180, 406, "2个内容"),
                    ocr_item(131, 444, 158, 460, "今天"),
                    ocr_item(131, 479, 387, 498, "今天的文章"),
                    ocr_item(130, 522, 232, 540, "阅读 1万 赞 10"),
                ]
            )
        )

        page = reader.analyze(self.image)

        self.assertEqual(page.pinned_expand_point, (152, 395))
        self.assertEqual(len(page.cards), 1)
        self.assertEqual(page.cards[0].date_label, "今天")

    def test_expanded_pinned_and_timeline_cards_are_separate(self) -> None:
        reader = HistoryScreenReader(
            FakeOcr(
                [
                    ocr_item(113, 344, 147, 363, "置顶"),
                    ocr_item(129, 407, 235, 426, "置顶文章一"),
                    ocr_item(129, 430, 232, 448, "阅读 1万 赞 10"),
                    ocr_item(130, 494, 379, 510, "置顶文章二"),
                    ocr_item(130, 535, 231, 554, "阅读 2万 赞 20"),
                    ocr_item(131, 598, 157, 613, "今天"),
                    ocr_item(130, 632, 386, 652, "普通文章"),
                    ocr_item(129, 676, 232, 694, "阅读 3万 赞 30"),
                ]
            )
        )

        page = reader.analyze(self.image)

        self.assertIsNone(page.pinned_expand_point)
        self.assertEqual(
            [(card.section, card.ocr_title) for card in page.cards],
            [
                ("pinned", "置顶文章一"),
                ("pinned", "置顶文章二"),
                ("timeline", "普通文章"),
            ],
        )

    def test_one_date_group_returns_all_main_and_child_articles(self) -> None:
        reader = HistoryScreenReader(
            FakeOcr(
                [
                    ocr_item(110, 220, 150, 240, "今天"),
                    ocr_item(125, 260, 370, 282, "主文章"),
                    ocr_item(125, 304, 230, 322, "阅读 1万 赞 10"),
                    ocr_item(125, 350, 370, 372, "子文章一"),
                    ocr_item(125, 394, 230, 412, "阅读 8000 赞 8"),
                    ocr_item(125, 440, 370, 462, "子文章二"),
                    ocr_item(125, 484, 230, 502, "阅读 7000 赞 7"),
                    ocr_item(110, 540, 150, 560, "昨天"),
                ]
            )
        )

        page = reader.analyze(self.image)

        today_cards = [card for card in page.cards if card.date_label == "今天"]
        self.assertEqual(
            [card.ocr_title for card in today_cards],
            ["主文章", "子文章一", "子文章二"],
        )
        self.assertEqual(page.visible_date_labels, ("今天", "昨天"))

    def test_sticker_section_below_today_is_not_an_article_card(self) -> None:
        reader = HistoryScreenReader(
            FakeOcr(
                [
                    ocr_item(110, 220, 150, 240, "今天"),
                    ocr_item(125, 260, 370, 282, "normal article"),
                    ocr_item(125, 304, 230, 322, "阅读 1000 赞 1"),
                    ocr_item(110, 360, 150, 380, "贴图"),
                    ocr_item(125, 400, 370, 422, "sticker caption"),
                    ocr_item(125, 444, 230, 462, "阅读 999 赞 9"),
                ]
            )
        )

        page = reader.analyze(self.image)

        self.assertEqual([card.ocr_title for card in page.cards], ["normal article"])

    def test_two_column_sticker_cards_are_classified_not_opened_as_articles(self) -> None:
        reader = HistoryScreenReader(
            FakeOcr(
                [
                    ocr_item(110, 220, 150, 240, "今天"),
                    ocr_item(125, 260, 265, 282, "左侧贴图标题"),
                    ocr_item(125, 304, 230, 322, "阅读 972 赞 9"),
                    ocr_item(330, 260, 470, 282, "右侧贴图标题"),
                    ocr_item(330, 304, 435, 322, "阅读 699 赞 5"),
                ]
            )
        )

        page = reader.analyze(self.image)

        # 双列贴图的两组文字会被 OCR 合并为一个候选；关键是该候选
        # 必须标为贴图，不能进入文章 URL 提取流程。
        self.assertEqual([card.card_type for card in page.cards], ["sticker"])
        self.assertIn("左侧贴图标题", page.cards[0].ocr_title)
        self.assertIn("右侧贴图标题", page.cards[0].ocr_title)

    def test_similar_titles_remain_separate_cards(self) -> None:
        reader = HistoryScreenReader(
            FakeOcr(
                [
                    ocr_item(110, 220, 150, 240, "今天"),
                    ocr_item(125, 260, 370, 282, "今日最佳：JSON是谁？"),
                    ocr_item(125, 304, 230, 322, "阅读 1万 赞 10"),
                    ocr_item(125, 350, 370, 372, "今日最佳：JSON到底是谁？"),
                    ocr_item(125, 394, 230, 412, "阅读 9000 赞 9"),
                    ocr_item(110, 450, 150, 470, "昨天"),
                ]
            )
        )

        page = reader.analyze(self.image)

        self.assertEqual(len([card for card in page.cards if card.date_label == "今天"]), 2)

    def test_cards_above_next_date_inherit_previous_active_date(self) -> None:
        reader = HistoryScreenReader(
            FakeOcr(
                [
                    ocr_item(125, 60, 370, 82, "滚动后仍属于今天的子文章"),
                    ocr_item(125, 104, 230, 122, "阅读 6000 赞 6"),
                    ocr_item(110, 170, 150, 190, "昨天"),
                    ocr_item(125, 214, 370, 236, "昨天文章"),
                    ocr_item(125, 258, 230, 276, "阅读 5000 赞 5"),
                ]
            )
        )

        page = reader.analyze(self.image, inherited_date_label="今天")

        self.assertEqual(page.cards[0].date_label, "今天")
        self.assertEqual(page.cards[0].ocr_title, "滚动后仍属于今天的子文章")
        self.assertEqual(page.cards[1].date_label, "昨天")

    def test_sticky_tabs_do_not_hide_cards_before_next_date(self) -> None:
        reader = HistoryScreenReader(
            FakeOcr(
                [
                    ocr_item(110, 80, 150, 100, "全部"),
                    ocr_item(170, 80, 210, 100, "贴图"),
                    ocr_item(230, 80, 270, 100, "文章"),
                    ocr_item(125, 140, 370, 162, "今天滚动后的文章一"),
                    ocr_item(125, 184, 230, 202, "阅读 6000 赞 6"),
                    ocr_item(125, 230, 370, 252, "今天滚动后的文章二"),
                    ocr_item(125, 274, 230, 292, "阅读 5000 赞 5"),
                    ocr_item(110, 330, 150, 350, "昨天"),
                    ocr_item(125, 380, 370, 402, "昨天文章"),
                    ocr_item(125, 424, 230, 442, "阅读 4000 赞 4"),
                ]
            )
        )

        page = reader.analyze(self.image, inherited_date_label="今天")

        self.assertEqual(
            [(card.date_label, card.ocr_title) for card in page.cards],
            [
                ("今天", "今天滚动后的文章一"),
                ("今天", "今天滚动后的文章二"),
                ("昨天", "昨天文章"),
            ],
        )

    def test_structure_signature_ignores_dynamic_thumbnail_pixels(self) -> None:
        items = [
            ocr_item(110, 220, 150, 240, "今天"),
            ocr_item(125, 260, 370, 282, "同一篇文章"),
            ocr_item(125, 304, 230, 322, "阅读 1万 赞 10"),
        ]
        reader = HistoryScreenReader(FakeOcr(items))
        white = Image.new("RGB", (600, 800), "white")
        black = Image.new("RGB", (600, 800), "black")

        self.assertEqual(
            reader.analyze(white).structure_signature,
            reader.analyze(black).structure_signature,
        )

    def test_retry_key_is_stable_when_ocr_title_changes_slightly(self) -> None:
        first_reader = HistoryScreenReader(
            FakeOcr(
                [
                    ocr_item(110, 220, 150, 240, "今天"),
                    ocr_item(125, 260, 370, 282, "OpenAI 新模型"),
                    ocr_item(125, 304, 230, 322, "阅读 1万 赞 10"),
                ]
            )
        )
        second_reader = HistoryScreenReader(
            FakeOcr(
                [
                    ocr_item(110, 220, 150, 240, "今天"),
                    ocr_item(125, 260, 370, 282, "OpenAl 新模型"),
                    ocr_item(125, 304, 230, 322, "阅读 1万 赞 10"),
                ]
            )
        )

        first_card = first_reader.analyze(self.image).cards[0]
        second_card = second_reader.analyze(self.image).cards[0]

        self.assertNotEqual(first_card.ocr_title, second_card.ocr_title)
        self.assertEqual(first_card.visual_key, second_card.visual_key)

    def test_thumbnail_anchor_survives_small_ocr_title_change(self) -> None:
        image = Image.new("RGB", (600, 800), "white")
        draw = ImageDraw.Draw(image)
        draw.rectangle((430, 250, 540, 320), fill="navy")
        draw.ellipse((450, 265, 510, 315), fill="yellow")
        first_reader = HistoryScreenReader(
            FakeOcr(
                [
                    ocr_item(110, 220, 150, 240, "今天"),
                    ocr_item(125, 260, 370, 282, "OpenAI 新模型"),
                    ocr_item(125, 304, 230, 322, "阅读 1万 赞 10"),
                ]
            )
        )
        second_reader = HistoryScreenReader(
            FakeOcr(
                [
                    ocr_item(110, 220, 150, 240, "今天"),
                    ocr_item(125, 260, 370, 282, "OpenAl 新模型"),
                    ocr_item(125, 304, 230, 322, "阅读 1万 赞 10"),
                ]
            )
        )

        first_card = first_reader.analyze(image).cards[0]
        second_card = second_reader.analyze(image).cards[0]

        self.assertTrue(first_card.thumbnail_hash)
        self.assertEqual(first_card.anchor_key, second_card.anchor_key)

    def test_thumbnail_anchor_survives_brightness_and_one_pixel_shift(self) -> None:
        base = Image.new("RGB", (600, 800), "white")
        base_draw = ImageDraw.Draw(base)
        base_draw.rectangle((430, 250, 540, 320), fill="navy")
        base_draw.ellipse((450, 265, 510, 315), fill="yellow")
        brighter = ImageEnhance.Brightness(base).enhance(1.08)
        shifted = Image.new("RGB", base.size, "white")
        shifted.paste(base.crop((420, 240, 560, 330)), (421, 240))
        reader = HistoryScreenReader(
            FakeOcr(
                [
                    ocr_item(110, 220, 150, 240, "今天"),
                    ocr_item(125, 260, 370, 282, "同一篇文章"),
                    ocr_item(125, 304, 230, 322, "阅读 1万 赞 10"),
                ]
            )
        )

        base_card, brighter_card, shifted_card = [
            reader.analyze(image).cards[0] for image in (base, brighter, shifted)
        ]

        self.assertTrue(same_card_anchor(base_card, brighter_card))
        self.assertTrue(same_card_anchor(base_card, shifted_card))

    def test_same_thumbnail_does_not_merge_different_titles(self) -> None:
        first = HistoryCard(
            section="timeline",
            date_label="今天",
            ocr_title="第一篇完全不同的文章",
            click_x=100,
            click_y=200,
            visual_key="first",
            thumbnail_hash="0000000000000000",
        )
        second = HistoryCard(
            section="timeline",
            date_label="今天",
            ocr_title="第二篇没有关系的内容",
            click_x=100,
            click_y=300,
            visual_key="second",
            thumbnail_hash="0000000000000000",
        )

        self.assertFalse(same_card_anchor(first, second))

    def test_same_thumbnail_matches_title_fragment_after_scroll(self) -> None:
        full = HistoryCard(
            section="timeline",
            date_label="今天",
            ocr_title="Agent终于不再用完即忘：开源MindMemOS让记忆持续进化",
            click_x=100,
            click_y=200,
            visual_key="full",
            thumbnail_hash="0011223344556677",
        )
        fragment = HistoryCard(
            section="timeline",
            date_label="今天",
            ocr_title="开源MindMemOS让记忆持续进化",
            click_x=100,
            click_y=300,
            visual_key="fragment",
            thumbnail_hash="0011223344556677",
        )

        self.assertTrue(same_card_anchor(full, fragment))

    def test_page_header_text_does_not_inherit_previous_date(self) -> None:
        reader = HistoryScreenReader(
            FakeOcr(
                [
                    ocr_item(110, 80, 150, 100, "全部"),
                    ocr_item(170, 80, 210, 100, "贴图"),
                    ocr_item(230, 80, 270, 100, "文章"),
                    ocr_item(125, 160, 370, 182, "账号简介或栏目文字"),
                    ocr_item(125, 204, 230, 222, "阅读 1万 赞 10"),
                ]
            )
        )

        page = reader.analyze(self.image, inherited_date_label="今天")

        self.assertEqual(page.cards, ())



if __name__ == "__main__":
    unittest.main()
