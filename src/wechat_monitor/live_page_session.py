"""在已打开的微信页面上逐步诊断，不重新启动历史消息流程。"""

from dataclasses import asdict, dataclass
from datetime import datetime
import json
from pathlib import Path
import time
from typing import Callable

from PIL import Image

from .history_reader import HistoryCard, HistoryPage, HistoryScreenReader
from .windows_adapter import PageSession, WeChatWindows


class LivePageSessionError(RuntimeError):
    """当前页面不满足单步诊断的安全前提。"""


@dataclass(frozen=True)
class LivePageSnapshot:
    phase: str
    container_handle: int
    image_size: tuple[int, int]
    visible_dates: tuple[str, ...]
    tab_labels: tuple[str, ...]
    today_article_count: int
    chrome_controls: tuple[dict[str, str], ...]


class LivePageSessionRunner:
    """把“当前已经打开的页面”作为唯一工作对象。

    这是现场诊断工具，不是扫描器：它绝不点击“查看历史消息”、不关闭页面，
    也不会在任何失败后回到资料页重试。
    """

    def __init__(
        self,
        *,
        data_dir: Path,
        windows: WeChatWindows,
        history_reader: HistoryScreenReader,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.data_dir = data_dir
        self.windows = windows
        self.history_reader = history_reader
        self.clock = clock
        self.sleeper = sleeper

    @staticmethod
    def _history_evidence(page: HistoryPage) -> bool:
        return bool(page.cards or page.visible_date_labels or page.tab_points)

    @staticmethod
    def _today_articles(page: HistoryPage) -> list[HistoryCard]:
        return [
            card
            for card in page.cards
            if card.section == "timeline"
            and card.date_label == "今天"
            and card.card_type == "article"
        ]

    def _run_dir(self, run_id: str) -> Path:
        run_dir = self.data_dir / "runs" / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        return run_dir

    def _current_page(self):
        pages = self.windows.list_companion_windows()
        if len(pages) != 1:
            raise LivePageSessionError(
                f"当前可见伴随页面应唯一，实际为 {len(pages)}；不执行页面动作"
            )
        return pages[0]

    @staticmethod
    def _chrome_controls(window) -> tuple[dict[str, str], ...]:
        controls: list[dict[str, str]] = []
        for control in WeChatWindows._walk_controls(
            window,
            maximum_controls=80,
            enter_documents=False,
        ):
            info = control.element_info
            name = " ".join((info.name or "").split())
            if not name and info.control_type not in {"Button", "Document"}:
                continue
            controls.append(
                {
                    "control_type": str(info.control_type),
                    "name": name[:120],
                    "automation_id": str(info.automation_id or ""),
                }
            )
        return tuple(controls)

    def _capture_history_snapshot(self, window) -> tuple[Image.Image, HistoryPage]:
        image = self.windows.capture(window)
        return image, self.history_reader.analyze(image)

    def inspect_current_page(self, *, run_id: str) -> LivePageSnapshot:
        """只读取当前页面并落盘，不产生任何点击。"""

        window = self._current_page()
        image, page = self._capture_history_snapshot(window)
        today_articles = self._today_articles(page)
        phase = "history" if self._history_evidence(page) else "unclassified_web_page"
        snapshot = LivePageSnapshot(
            phase=phase,
            container_handle=window.handle,
            image_size=image.size,
            visible_dates=page.visible_date_labels,
            tab_labels=tuple(label for label, _x, _y in page.tab_points),
            today_article_count=len(today_articles),
            chrome_controls=self._chrome_controls(window),
        )
        run_dir = self._run_dir(run_id)
        image.save(run_dir / "live-page-current.png")
        self._write_state(run_dir, snapshot, action="inspect_current_page")
        return snapshot

    def open_current_today_article(
        self,
        *,
        run_id: str,
        timeout_seconds: float = 8.0,
    ) -> LivePageSnapshot:
        """从当前历史页只点击一次今天文章，并等待同页状态离开历史契约。"""

        window = self._current_page()
        image, page = self._capture_history_snapshot(window)
        candidates = self._today_articles(page)
        if not self._history_evidence(page):
            raise LivePageSessionError("当前页面未确认是历史页，不点击")
        if len(candidates) != 1:
            raise LivePageSessionError(
                f"当前截图中的今天普通文章应唯一，实际为 {len(candidates)}；不点击"
            )

        card = candidates[0]
        self.windows.click_relative(
            window,
            x=card.click_x,
            y=card.click_y,
            expected_image_size=image.size,
        )
        started_at = self.clock()
        latest_image = image
        latest_page = page
        while self.clock() - started_at < timeout_seconds:
            if window.handle != self._current_page().handle:
                raise LivePageSessionError("点击后页面容器发生歧义变化，不继续")
            latest_image, latest_page = self._capture_history_snapshot(window)
            if not self._history_evidence(latest_page):
                snapshot = LivePageSnapshot(
                    phase="article_transition_observed",
                    container_handle=window.handle,
                    image_size=latest_image.size,
                    visible_dates=(),
                    tab_labels=(),
                    today_article_count=0,
                    chrome_controls=self._chrome_controls(window),
                )
                run_dir = self._run_dir(run_id)
                latest_image.save(run_dir / "live-page-after-card-click.png")
                self._write_state(
                    run_dir,
                    snapshot,
                    action="open_current_today_article",
                    details={"card_title": card.ocr_title[:120]},
                )
                return snapshot
            self.sleeper(0.5)

        run_dir = self._run_dir(run_id)
        latest_image.save(run_dir / "live-page-card-click-timeout.png")
        raise LivePageSessionError(
            "已点击当前今天文章，但页面仍保持历史页契约；不重新打开历史消息"
        )

    def return_current_article_to_history(self, *, run_id: str) -> LivePageSnapshot:
        """从当前同窗文章页返回历史页，不关闭页面也不重新打开历史消息。"""

        window = self._current_page()
        image, page = self._capture_history_snapshot(window)
        if self._history_evidence(page):
            raise LivePageSessionError("当前已经是历史页，不执行返回")
        history = PageSession(
            kind="history",
            surface_kind="top_level",
            container=window,
            root=window,
            token=f"history:handle:{window.handle}",
            owns_page=False,
        )
        article = PageSession(
            kind="article",
            surface_kind="top_level",
            container=window,
            root=window,
            token=f"article:handle:{window.handle}",
            owns_page=False,
        )
        self.windows.close_current_browser_tab(article)
        deadline = self.clock() + 10.0
        while self.clock() < deadline:
            final_image, final_page = self._capture_history_snapshot(window)
            if self._history_evidence(final_page):
                break
            self.sleeper(0.5)
        else:
            raise LivePageSessionError("关闭文章标签后未确认历史页；不重新打开历史消息")
        final_image, final_page = self._capture_history_snapshot(window)
        if not self._history_evidence(final_page):
            raise LivePageSessionError("返回后未确认历史页；不重新打开历史消息")
        snapshot = LivePageSnapshot(
            phase="history",
            container_handle=window.handle,
            image_size=final_image.size,
            visible_dates=final_page.visible_date_labels,
            tab_labels=tuple(label for label, _x, _y in final_page.tab_points),
            today_article_count=len(self._today_articles(final_page)),
            chrome_controls=self._chrome_controls(window),
        )
        run_dir = self._run_dir(run_id)
        final_image.save(run_dir / "live-page-after-return.png")
        self._write_state(run_dir, snapshot, action="return_current_article_to_history")
        return snapshot

    @staticmethod
    def _write_state(
        run_dir: Path,
        snapshot: LivePageSnapshot,
        *,
        action: str,
        details: dict[str, str] | None = None,
    ) -> None:
        payload = {
            "observed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "action": action,
            "ownership": "user_preexisting_page_never_close",
            "snapshot": asdict(snapshot),
            "details": details or {},
        }
        (run_dir / "live-page-session.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
