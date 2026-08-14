import unittest

import numpy as np
from PIL import Image, ImageDraw

from src.wechat_monitor.screen_reader import ContactsScreenReader, ScreenReadError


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


class ContactsScreenReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.image = Image.new("RGB", (700, 640), "white")

    def test_group_headers_are_not_account_rows(self) -> None:
        reader = ContactsScreenReader(
            FakeOcr(
                [
                    ocr_item(76, 90, 198, 110, "公众号、服务号"),
                    ocr_item(257, 92, 273, 106, "15"),
                    ocr_item(94, 120, 105, 138, "A"),
                    ocr_item(132, 140, 184, 160, "APPSO"),
                    ocr_item(94, 180, 105, 198, "C"),
                    ocr_item(132, 220, 205, 240, "差评X.PIN"),
                ]
            )
        )

        probe = reader.analyze(self.image)

        self.assertEqual(probe.expected_account_count, 15)
        self.assertEqual(
            [row.display_name for row in probe.visible_accounts],
            ["APPSO", "差评X.PIN"],
        )

    def test_missing_count_is_explicit_failure(self) -> None:
        reader = ContactsScreenReader(
            FakeOcr([ocr_item(76, 90, 198, 110, "公众号、服务号")])
        )

        with self.assertRaisesRegex(ScreenReadError, "账号数量"):
            reader.analyze(self.image)

    def test_fullscreen_count_can_be_farther_from_section_title(self) -> None:
        fullscreen = Image.new("RGB", (1920, 1080), "white")
        reader = ContactsScreenReader(
            FakeOcr(
                [
                    ocr_item(79, 142, 197, 162, "V公众号、服务号"),
                    ocr_item(358, 143, 378, 159, "86"),
                    ocr_item(132, 220, 310, 240, "奥地利Grass格拉斯五金"),
                ]
            )
        )

        probe = reader.analyze(fullscreen)

        self.assertEqual(probe.expected_account_count, 86)

    def test_medium_window_count_keeps_observed_166_pixel_gap(self) -> None:
        medium = Image.new("RGB", (937, 807), "white")
        reader = ContactsScreenReader(
            FakeOcr(
                [
                    ocr_item(86, 143, 204, 160, "公众号、服务号"),
                    ocr_item(370, 143, 390, 159, "86"),
                    ocr_item(132, 220, 310, 240, "奥地利Grass格拉斯五金"),
                ]
            )
        )

        probe = reader.analyze(medium)

        self.assertEqual(probe.expected_account_count, 86)

    def test_profile_name_allows_small_ocr_overlap_with_wechat_line(self) -> None:
        reader = ContactsScreenReader(
            FakeOcr(
                [
                    ocr_item(400, 95, 480, 119, "柏厨家居"),
                    # 真实现场中两行 OCR 边框重叠 1 像素。
                    ocr_item(400, 118, 560, 140, "微信号：masked-id"),
                    ocr_item(500, 270, 610, 292, "查看历史消息"),
                ]
            )
        )

        profile = reader.read_selected_profile(self.image)

        self.assertEqual(profile.display_name, "柏厨家居")
        self.assertEqual(profile.wechat_id, "masked-id")

    def test_profile_name_ignores_nearby_avatar_ocr_noise(self) -> None:
        reader = ContactsScreenReader(
            FakeOcr(
                [
                    ocr_item(434, 96, 502, 117, "Target"),
                    ocr_item(382, 106, 399, 123, "HZ)"),
                    ocr_item(432, 121, 586, 140, "微信号：target-id"),
                    ocr_item(500, 270, 610, 292, "查看历史消息"),
                ]
            )
        )

        profile = reader.read_selected_profile(self.image)

        self.assertEqual(profile.display_name, "Target")
        self.assertEqual(profile.wechat_id, "target-id")

    def test_cached_count_is_used_when_scrollbar_hides_number(self) -> None:
        reader = ContactsScreenReader(
            FakeOcr(
                [
                    ocr_item(84, 90, 198, 110, "V公众号、服务号"),
                    ocr_item(145, 140, 184, 160, "APPSO"),
                ]
            )
        )

        probe = reader.analyze(self.image, expected_account_count=15)

        self.assertEqual(probe.expected_account_count, 15)

    def test_collapsed_section_header_can_be_located_without_account_rows(self) -> None:
        reader = ContactsScreenReader(
            FakeOcr([ocr_item(84, 140, 205, 160, "V公众号、服务号")])
        )

        section = reader.read_section_header(self.image)

        self.assertEqual(section.center_y, 150)

    def test_split_section_header_parts_are_merged(self) -> None:
        reader = ContactsScreenReader(
            FakeOcr(
                [
                    ocr_item(85, 142, 155, 162, "V公众号", 0.879),
                    ocr_item(148, 143, 203, 161, "服务号", 1.0),
                ]
            )
        )

        section = reader.read_section_header(self.image)

        self.assertEqual(section.text, "V公众号服务号")
        self.assertEqual((section.left, section.right), (85, 203))

    def test_contacts_top_uses_management_marker(self) -> None:
        at_top = ContactsScreenReader(
            FakeOcr([ocr_item(128, 85, 232, 112, "通讯录管理")])
        )
        scrolled = ContactsScreenReader(
            FakeOcr([ocr_item(85, 91, 204, 111, "V公众号、服务号")])
        )

        self.assertTrue(at_top.is_at_contacts_top(self.image))
        self.assertFalse(scrolled.is_at_contacts_top(self.image))

    def test_contacts_top_accepts_first_group_marker_when_management_is_hidden(self) -> None:
        at_top = ContactsScreenReader(
            FakeOcr(
                [
                    ocr_item(85, 91, 204, 111, "V公众号、服务号"),
                    ocr_item(96, 135, 108, 154, "A", 0.88),
                ]
            )
        )
        middle = ContactsScreenReader(
            FakeOcr(
                [
                    ocr_item(85, 91, 204, 111, "V公众号、服务号"),
                    ocr_item(96, 135, 108, 154, "M", 0.88),
                ]
            )
        )

        self.assertTrue(at_top.is_at_contacts_top(self.image))
        self.assertFalse(middle.is_at_contacts_top(self.image))

    def test_owner_fingerprint_does_not_depend_on_section_left_edge(self) -> None:
        image = Image.new("RGB", (700, 640), "white")
        for x in range(18, 58):
            for y in range(40, 80):
                image.putpixel((x, y), ((x * 7) % 255, (y * 5) % 255, 80))

        without_arrow = ContactsScreenReader(
            FakeOcr(
                [
                    ocr_item(103, 90, 198, 110, "公众号、服务号"),
                    ocr_item(257, 92, 273, 106, "15"),
                    ocr_item(145, 140, 184, 160, "APPSO"),
                ]
            )
        ).analyze(image)
        with_arrow = ContactsScreenReader(
            FakeOcr(
                [
                    ocr_item(84, 90, 198, 110, "V公众号、服务号"),
                    ocr_item(257, 92, 273, 106, "15"),
                    ocr_item(145, 140, 184, 160, "APPSO"),
                ]
            )
        ).analyze(image)

        self.assertEqual(
            without_arrow.owner_profile_hash,
            with_arrow.owner_profile_hash,
        )

    def test_owner_fingerprint_does_not_depend_on_sticky_header_y(self) -> None:
        image = Image.new("RGB", (700, 640), "white")
        for x in range(18, 58):
            for y in range(34, 76):
                image.putpixel((x, y), ((x * 7) % 255, (y * 5) % 255, 80))

        top_layout = ContactsScreenReader(
            FakeOcr(
                [
                    ocr_item(84, 140, 205, 160, "V公众号、服务号"),
                    ocr_item(257, 142, 273, 158, "15"),
                    ocr_item(145, 190, 184, 210, "APPSO"),
                ]
            )
        ).analyze(image)
        sticky_layout = ContactsScreenReader(
            FakeOcr(
                [
                    ocr_item(84, 90, 205, 110, "V公众号、服务号"),
                    ocr_item(145, 140, 184, 160, "APPSO"),
                ]
            )
        ).analyze(image, expected_account_count=15)

        self.assertEqual(
            top_layout.owner_profile_hash,
            sticky_layout.owner_profile_hash,
        )

    def test_account_row_key_does_not_depend_on_selection_background(self) -> None:
        white = Image.new("RGB", (700, 640), "white")
        selected = Image.new("RGB", (700, 640), "white")
        selected_draw = ImageDraw.Draw(selected)
        selected_draw.rectangle((60, 120, 280, 180), fill=(0, 180, 110))
        for image in (white, selected):
            draw = ImageDraw.Draw(image)
            draw.rectangle((101, 139, 123, 161), fill="navy")
            draw.line((103, 141, 121, 159), fill="yellow", width=3)

        ocr = FakeOcr(
            [
                ocr_item(84, 90, 205, 110, "V公众号、服务号"),
                ocr_item(257, 92, 273, 106, "15"),
                ocr_item(145, 140, 184, 160, "APPSO"),
            ]
        )
        reader = ContactsScreenReader(ocr)

        white_key = reader.analyze(white).visible_accounts[0].visual_key
        selected_key = reader.analyze(selected).visible_accounts[0].visual_key

        self.assertEqual(white_key, selected_key)

    def test_same_display_names_have_distinct_same_screen_keys(self) -> None:
        reader = ContactsScreenReader(
            FakeOcr(
                [
                    ocr_item(84, 90, 205, 110, "V公众号、服务号"),
                    ocr_item(257, 92, 273, 106, "15"),
                    ocr_item(145, 140, 220, 160, "同名账号"),
                    ocr_item(145, 200, 220, 220, "同名账号"),
                ]
            )
        )

        rows = reader.analyze(self.image).visible_accounts

        self.assertEqual(len(rows), 2)
        self.assertNotEqual(rows[0].visual_key, rows[1].visual_key)

    def test_selected_truncated_row_uses_full_profile_name(self) -> None:
        truncated_reader = ContactsScreenReader(
            FakeOcr(
                [
                    ocr_item(84, 90, 205, 110, "V公众号、服务号"),
                    ocr_item(257, 92, 273, 106, "15"),
                    ocr_item(145, 150, 220, 170, "NUOMI诺米"),
                    ocr_item(145, 210, 270, 230, "NUOMI诺米美家生..."),
                    ocr_item(400, 90, 570, 112, "NUOMI诺米美家生活"),
                    ocr_item(400, 120, 560, 140, "微信号：nuomiwujin"),
                ]
            )
        )
        full_reader = ContactsScreenReader(
            FakeOcr(
                [
                    ocr_item(84, 90, 205, 110, "V公众号、服务号"),
                    ocr_item(257, 92, 273, 106, "15"),
                    ocr_item(145, 150, 220, 170, "NUOMI诺米"),
                    ocr_item(145, 210, 280, 230, "NUOMI诺米美家生活"),
                    ocr_item(400, 90, 570, 112, "NUOMI诺米美家生活"),
                    ocr_item(400, 120, 560, 140, "微信号：nuomiwujin"),
                ]
            )
        )

        truncated_rows = truncated_reader.analyze(self.image).visible_accounts
        full_rows = full_reader.analyze(self.image).visible_accounts

        self.assertEqual(truncated_rows[1].display_name, "NUOMI诺米美家生活")
        self.assertEqual(truncated_rows[1].visual_key, full_rows[1].visual_key)

    def test_partially_visible_bottom_row_is_not_clickable(self) -> None:
        reader = ContactsScreenReader(
            FakeOcr(
                [
                    ocr_item(84, 90, 205, 110, "V公众号、服务号"),
                    ocr_item(257, 92, 273, 106, "15"),
                    ocr_item(145, 140, 220, 160, "完整账号"),
                    ocr_item(145, 625, 220, 639, "底部残行"),
                ]
            )
        )

        rows = reader.analyze(self.image).visible_accounts

        self.assertEqual([row.display_name for row in rows], ["完整账号"])

    def test_partially_visible_top_row_is_not_clickable(self) -> None:
        reader = ContactsScreenReader(
            FakeOcr(
                [
                    ocr_item(84, 90, 205, 110, "V公众号、服务号"),
                    ocr_item(257, 92, 273, 106, "15"),
                    ocr_item(145, 116, 220, 130, "jtHub"),
                    ocr_item(145, 150, 220, 170, "完整账号"),
                ]
            )
        )

        rows = reader.analyze(self.image).visible_accounts

        self.assertEqual([row.display_name for row in rows], ["完整账号"])


if __name__ == "__main__":
    unittest.main()
