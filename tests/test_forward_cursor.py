from dataclasses import dataclass
import unittest

from src.wechat_monitor.forward_cursor import ForwardAccountCursor, ForwardCursorError


@dataclass(frozen=True)
class Row:
    visual_key: str


def rows(*keys: str) -> tuple[Row, ...]:
    return tuple(Row(key) for key in keys)


class ForwardAccountCursorTests(unittest.TestCase):
    def test_known_processed_alias_is_not_returned_again_without_scroll(self) -> None:
        cursor = ForwardAccountCursor(
            processed_keys=("account-a",),
            key_aliases={"visual-a": "account-a"},
        )

        observation = cursor.observe(rows("visual-a"))

        self.assertEqual(observation.new_rows, ())

    def test_known_account_alias_keeps_anchor_when_long_name_signature_changes(self) -> None:
        cursor = ForwardAccountCursor(
            key_aliases={
                "awe-full": "awe-account",
                "awe-truncated": "awe-account",
            }
        )
        first = (
            Row("software"),
            Row("awe-full"),
        )
        for row in first:
            cursor.mark_processed(row.visual_key)
        cursor.prepare_scroll(first)

        observation = cursor.observe(
            (
                Row("awe-truncated"),
                Row("borcci"),
            )
        )

        self.assertEqual(observation.matched_anchors, ("awe-account",))
        self.assertEqual(
            [row.visual_key for row in observation.new_rows],
            ["borcci"],
        )

    def test_small_scroll_only_returns_one_new_account(self) -> None:
        cursor = ForwardAccountCursor()
        first = rows("a", "b", "c", "d")
        self.assertEqual(
            [row.visual_key for row in cursor.observe(first).new_rows],
            ["a", "b", "c", "d"],
        )
        for row in first:
            cursor.mark_processed(row.visual_key)
        self.assertEqual(cursor.prepare_scroll(first), ("c", "d"))

        next_page = rows("c", "d", "e")
        observation = cursor.observe(next_page)
        self.assertEqual(observation.matched_anchors, ("c", "d"))
        self.assertEqual(
            [row.visual_key for row in observation.new_rows],
            ["e"],
        )

    def test_one_remaining_overlap_anchor_is_allowed(self) -> None:
        cursor = ForwardAccountCursor()
        first = rows("a", "b", "c")
        for row in first:
            cursor.mark_processed(row.visual_key)
        cursor.prepare_scroll(first)

        observation = cursor.observe(rows("c", "d", "e"))
        self.assertEqual(observation.matched_anchors, ("c",))
        self.assertEqual(
            [row.visual_key for row in observation.new_rows],
            ["d", "e"],
        )

    def test_second_to_last_anchor_is_allowed_when_last_row_ocr_is_missing(self) -> None:
        cursor = ForwardAccountCursor()
        first = rows("a", "b", "c")
        for row in first:
            cursor.mark_processed(row.visual_key)
        cursor.prepare_scroll(first)

        observation = cursor.observe(rows("b", "d"))

        self.assertEqual(observation.matched_anchors, ("b",))
        self.assertEqual(
            [row.visual_key for row in observation.new_rows],
            ["d"],
        )

    def test_unprocessed_row_recovered_before_anchor_is_processed_first(self) -> None:
        cursor = ForwardAccountCursor()
        first = rows("a", "c", "d")
        for row in first:
            cursor.mark_processed(row.visual_key)
        cursor.prepare_scroll(first)

        observation = cursor.observe(rows("b", "c", "d", "e"))

        self.assertEqual(observation.matched_anchors, ("c", "d"))
        self.assertEqual(
            [row.visual_key for row in observation.new_rows],
            ["b", "e"],
        )

    def test_missing_overlap_stops_instead_of_returning_to_top(self) -> None:
        cursor = ForwardAccountCursor()
        first = rows("a", "b", "c")
        for row in first:
            cursor.mark_processed(row.visual_key)
        cursor.prepare_scroll(first)

        with self.assertRaisesRegex(ForwardCursorError, "重叠锚点"):
            cursor.observe(rows("x", "y", "z"))

    def test_cannot_scroll_while_visible_account_is_unprocessed(self) -> None:
        cursor = ForwardAccountCursor()
        cursor.mark_processed("a")
        with self.assertRaisesRegex(ForwardCursorError, "未处理账号"):
            cursor.prepare_scroll(rows("a", "b"))


if __name__ == "__main__":
    unittest.main()
