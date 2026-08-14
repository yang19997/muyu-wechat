import unittest
from unittest.mock import patch

from src.wechat_monitor.cli import _safe_progress


class CliOutputTests(unittest.TestCase):
    def test_progress_output_error_does_not_escape(self) -> None:
        with patch("builtins.print", side_effect=OSError(22, "invalid argument")):
            _safe_progress("正在扫描")

    def test_unicode_progress_output_error_does_not_escape(self) -> None:
        error = UnicodeEncodeError("gbk", "・", 0, 1, "illegal multibyte sequence")
        with patch("builtins.print", side_effect=error):
            _safe_progress("标题・特殊字符")


if __name__ == "__main__":
    unittest.main()
