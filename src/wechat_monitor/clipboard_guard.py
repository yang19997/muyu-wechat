"""安全取得微信文章菜单复制到剪贴板的 URL。"""

import time
from uuid import uuid4

import win32clipboard

from .article_page import is_wechat_article_url


class ClipboardGuardError(RuntimeError):
    """剪贴板没有按预期得到微信文章 URL。"""


def _open_clipboard_with_retry(timeout_seconds: float = 1.0) -> None:
    deadline = time.monotonic() + timeout_seconds
    while True:
        try:
            win32clipboard.OpenClipboard()
            return
        except Exception as error:
            if time.monotonic() >= deadline:
                raise ClipboardGuardError("剪贴板正被其他程序占用") from error
            time.sleep(0.05)


def _write_text(value: str) -> None:
    _open_clipboard_with_retry()
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardText(value, win32clipboard.CF_UNICODETEXT)
    finally:
        win32clipboard.CloseClipboard()


def _read_text() -> str:
    _open_clipboard_with_retry()
    try:
        if not win32clipboard.IsClipboardFormatAvailable(win32clipboard.CF_UNICODETEXT):
            return ""
        return str(win32clipboard.GetClipboardData(win32clipboard.CF_UNICODETEXT))
    finally:
        win32clipboard.CloseClipboard()


class ClipboardGuard:
    """用随机标记隔离本次“复制链接”与用户原有剪贴板。"""

    def arm(self, run_id: str) -> str:
        sentinel = f"WECHAT_DISCOVERY_{run_id}_{uuid4().hex}"
        _write_text(sentinel)
        return sentinel

    def wait_for_wechat_url(
        self,
        *,
        sentinel: str,
        timeout_seconds: float = 5.0,
    ) -> str:
        deadline = time.monotonic() + timeout_seconds
        last_value = sentinel
        while time.monotonic() < deadline:
            value = _read_text().strip()
            if value != sentinel:
                last_value = value
                if is_wechat_article_url(value):
                    return value
            time.sleep(0.1)

        if not last_value or last_value == sentinel:
            raise ClipboardGuardError("复制链接后剪贴板没有变化")
        raise ClipboardGuardError("剪贴板内容不是微信文章 URL")
