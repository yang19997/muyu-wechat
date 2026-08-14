from pathlib import Path
import tempfile
import unittest

from PIL import Image

from src.wechat_monitor.history_reader import HistoryCard, HistoryPage
from src.wechat_monitor.live_page_session import LivePageSessionRunner


class FakeWindow:
    handle = 42


class FakeWindows:
    def __init__(self, images):
        self.window = FakeWindow()
        self.images = iter(images)
        self.clicks = []

    def list_companion_windows(self):
        return [self.window]

    def capture(self, _window):
        return next(self.images)

    def click_relative(self, _window, *, x, y, expected_image_size):
        self.clicks.append((x, y, expected_image_size))


class FakeHistoryReader:
    def __init__(self, pages):
        self.pages = iter(pages)

    def analyze(self, _image):
        return next(self.pages)


def history_page_with_today_card():
    return HistoryPage(
        cards=(
            HistoryCard(
                section="timeline",
                date_label="今天",
                ocr_title="今天的文章",
                click_x=220,
                click_y=360,
                visual_key="today-card",
            ),
        ),
        pinned_expand_point=None,
        has_loading_label=False,
        visible_date_labels=("今天", "昨天"),
        tab_points=(("全部", 100, 100),),
    )


class LivePageSessionTests(unittest.TestCase):
    @staticmethod
    def _runner(*, images, pages, data_dir):
        runner = LivePageSessionRunner(
            data_dir=Path(data_dir),
            windows=FakeWindows(images),
            history_reader=FakeHistoryReader(pages),
            clock=iter((0.0, 0.0)).__next__,
            sleeper=lambda _seconds: None,
        )
        runner._chrome_controls = lambda _window: ()
        return runner

    def test_inspect_current_page_never_clicks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runner = self._runner(
                images=[Image.new("RGB", (600, 400), "white")],
                pages=[history_page_with_today_card()],
                data_dir=directory,
            )

            snapshot = runner.inspect_current_page(run_id="live-1")

            self.assertEqual(snapshot.phase, "history")
            self.assertEqual(snapshot.today_article_count, 1)
            self.assertEqual(runner.windows.clicks, [])
            self.assertTrue(
                (Path(directory) / "runs" / "live-1" / "live-page-session.json").exists()
            )

    def test_open_today_article_clicks_once_and_never_reopens_history(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runner = self._runner(
                images=[
                    Image.new("RGB", (600, 400), "white"),
                    Image.new("RGB", (600, 400), "black"),
                ],
                pages=[
                    history_page_with_today_card(),
                    HistoryPage((), None, False),
                ],
                data_dir=directory,
            )

            snapshot = runner.open_current_today_article(run_id="live-2")

            self.assertEqual(snapshot.phase, "article_transition_observed")
            self.assertEqual(runner.windows.clicks, [(220, 360, (600, 400))])
            self.assertTrue(
                (Path(directory) / "runs" / "live-2" / "live-page-session.json").exists()
            )


if __name__ == "__main__":
    unittest.main()
