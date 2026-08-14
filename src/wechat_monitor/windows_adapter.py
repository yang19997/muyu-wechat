"""PC 微信窗口查找、截图和受控操作。"""

from dataclasses import dataclass
import hashlib
import os
import re
import time
from typing import Callable

from PIL import Image
from rapidocr_onnxruntime import RapidOCR
import win32api
import win32con
import win32gui
import win32process
from pywinauto import Desktop, mouse
from pywinauto.base_wrapper import BaseWrapper
from pywinauto.uia_defines import NoPatternInterfaceError

from .clipboard_guard import ClipboardGuard
from .article_menu_reader import ArticleMenuReadError, ArticleMenuScreenReader


MAIN_PROCESS_NAME = "weixin.exe"
COMPANION_PROCESS_NAME = "wechatappex.exe"
HISTORY_TITLES = {"公众号", "服务号"}
PUBLISHED_AT_PATTERN = re.compile(
    r"^\d{4}年\d{1,2}月\d{1,2}日\s+\d{1,2}:\d{2}$"
)
HISTORY_DATE_LABEL_PATTERN = re.compile(
    r"^(?:今天|昨天|前天|星期[一二三四五六日天]|\d{4}年\d{1,2}月\d{1,2}日|\d{1,2}月\d{1,2}日)$"
)


def _normalize_ui_text(value: str) -> str:
    """压缩普通空格和不可见空白，避免同一元数据被误判为变化。"""

    return " ".join(value.replace("\xa0", " ").split())


class WeChatWindowError(RuntimeError):
    """微信窗口缺失、歧义或不再可安全操作。"""


@dataclass(frozen=True)
class ArticleWindowMetadata:
    title: str
    account_name: str
    published_at: str


@dataclass
class PageSession:
    """一次界面动作确认出的页面及其承载方式。

    `container` 是可聚焦的顶层窗口；`root` 是当前页面的 UIA 内容根。
    二者分开后，业务层无需知道页面位于独立窗口还是微信主窗口右侧。
    """

    kind: str
    surface_kind: str
    container: BaseWrapper
    root: BaseWrapper
    token: str
    owns_page: bool
    last_bounds: tuple[int, int, int, int] | None = None

    @property
    def handle(self) -> int:
        return self.container.handle

    def window_text(self) -> str:
        if self.surface_kind == "top_level":
            return self.container.window_text()
        return "嵌入历史页" if self.kind == "history" else "嵌入文章页"


@dataclass(frozen=True)
class PageSnapshot:
    history_handles: frozenset[int]
    article_handles: frozenset[int]
    embedded_history_tokens: frozenset[str]
    embedded_article_tokens: frozenset[str]

    @property
    def top_level_handles(self) -> frozenset[int]:
        return self.history_handles | self.article_handles

    @property
    def embedded_root_identities(self) -> frozenset[str]:
        return frozenset(
            token.split(":", 1)[1]
            for token in (
                self.embedded_history_tokens | self.embedded_article_tokens
            )
        )


def _process_name(process_id: int) -> str:
    access = win32con.PROCESS_QUERY_INFORMATION | win32con.PROCESS_VM_READ
    handle = win32api.OpenProcess(access, False, process_id)
    try:
        return os.path.basename(win32process.GetModuleFileNameEx(handle, 0)).casefold()
    finally:
        handle.Close()


def _window_process_name(window: BaseWrapper) -> str:
    return _process_name(window.element_info.process_id)


class WeChatWindows:
    """只连接官方可见窗口，不访问数据库、Hook 或隐藏接口。"""

    def __init__(
        self,
        *,
        desktop_factory: Callable = Desktop,
        article_menu_reader: ArticleMenuScreenReader | None = None,
    ) -> None:
        self._desktop_factory = desktop_factory
        self._article_menu_reader = article_menu_reader

    def _visual_article_menu_reader(self) -> ArticleMenuScreenReader:
        if self._article_menu_reader is None:
            self._article_menu_reader = ArticleMenuScreenReader(RapidOCR())
        return self._article_menu_reader

    def _visible_windows(self) -> list[BaseWrapper]:
        desktop = self._desktop_factory(backend="uia")
        windows = desktop.windows(visible_only=True)
        if windows:
            return windows

        # Python 3.12 + pywinauto 组合下，Desktop().windows() 可能返回空列表，
        # 即使 UIA 仍可按已知原生句柄正常连接。此处只补齐顶层句柄枚举，后续
        # 仍使用 UIA Wrapper 读取页面契约，不降级为按标题或坐标操作。
        handles: list[int] = []

        def collect_visible(handle: int, _extra: object) -> bool:
            if win32gui.IsWindowVisible(handle):
                handles.append(handle)
            return True

        win32gui.EnumWindows(collect_visible, None)
        wrappers: list[BaseWrapper] = []
        for handle in handles:
            try:
                wrapper = desktop.window(handle=handle).wrapper_object()
                if wrapper.is_visible():
                    wrappers.append(wrapper)
            except Exception:
                continue
        return wrappers

    @staticmethod
    def _require_one(windows: list[BaseWrapper], label: str) -> BaseWrapper:
        if len(windows) != 1:
            titles = [window.window_text() for window in windows]
            raise WeChatWindowError(
                f"{label}窗口数量应为 1，实际为 {len(windows)}：{titles}"
            )
        return windows[0]

    @staticmethod
    def _find_chrome_controls(
        window: BaseWrapper,
        *,
        control_type: str,
        name: str,
        name_contains: bool = False,
    ) -> list[BaseWrapper]:
        """只搜索窗口外壳，跳过可能包含整篇正文的 Document 子树。"""

        matches: list[BaseWrapper] = []
        pending = list(window.children())
        while pending:
            control = pending.pop()
            if control.element_info.control_type == "Document":
                continue
            control_name = _normalize_ui_text(control.element_info.name)
            expected_name = _normalize_ui_text(name)
            matches_name = (
                expected_name.casefold() in control_name.casefold()
                if name_contains
                else control_name == expected_name
            )
            if (
                control.element_info.control_type == control_type
                and matches_name
                and control.is_visible()
            ):
                matches.append(control)
            try:
                pending.extend(control.children())
            except Exception:
                continue
        return matches

    @staticmethod
    def _find_document_controls(
        window: BaseWrapper,
        *,
        control_type: str,
        name: str,
    ) -> list[BaseWrapper]:
        """历史页标签位于 Document 内，只读取指定名称的短控件。"""

        matches: list[BaseWrapper] = []
        pending = list(window.children())
        while pending:
            control = pending.pop()
            if (
                control.element_info.control_type == control_type
                and control.element_info.name == name
                and control.is_visible()
            ):
                matches.append(control)
            try:
                pending.extend(control.children())
            except Exception:
                continue
        return matches

    @staticmethod
    def _read_history_date_labels(
        window: BaseWrapper,
        *,
        maximum_controls: int = 160,
    ) -> tuple[str, ...]:
        """只读取历史页可访问性树中的日期标签，不读取或保存文章正文。"""

        labels: list[str] = []
        pending = list(window.children())
        inspected = 0
        while pending and inspected < maximum_controls:
            control = pending.pop(0)
            inspected += 1
            try:
                if not control.is_visible():
                    continue
                value = _normalize_ui_text(control.element_info.name)
                if HISTORY_DATE_LABEL_PATTERN.fullmatch(value):
                    labels.append(value)
                pending.extend(control.children())
            except Exception:
                continue
        return tuple(labels)

    @staticmethod
    def _find_article_documents(window: BaseWrapper) -> list[BaseWrapper]:
        """文章 Document 可能嵌套在窗口外壳中，找到后不继续读取正文子树。"""

        documents: list[BaseWrapper] = []
        pending = list(window.children())
        while pending:
            control = pending.pop()
            if control.element_info.control_type == "Document":
                try:
                    if control.is_visible():
                        documents.append(control)
                except Exception:
                    continue
                continue
            try:
                pending.extend(control.children())
            except Exception:
                continue
        return documents

    @staticmethod
    def _read_document_header_controls(
        document: BaseWrapper,
        *,
        maximum_controls: int = 80,
    ) -> list[BaseWrapper]:
        """有限读取文章头部；达到上限就停止，不能遍历或保存整篇正文。"""

        controls: list[BaseWrapper] = []
        pending = list(document.children())
        while pending and len(controls) < maximum_controls:
            control = pending.pop(0)
            controls.append(control)
            # 正文容器无需进入；这里只找标题下方的公众号和发布时间。
            if control.element_info.automation_id in {"js_content", "js_article"}:
                continue
            try:
                pending.extend(control.children())
            except Exception:
                continue
        return controls

    @staticmethod
    def _walk_controls(
        root: BaseWrapper,
        *,
        maximum_controls: int = 500,
        enter_documents: bool = True,
    ) -> list[BaseWrapper]:
        controls: list[BaseWrapper] = []
        try:
            pending = list(root.children())
        except Exception:
            return controls
        while pending and len(controls) < maximum_controls:
            control = pending.pop()
            controls.append(control)
            if (
                not enter_documents
                and control.element_info.control_type == "Document"
            ):
                continue
            try:
                pending.extend(control.children())
            except Exception:
                continue
        return controls

    @staticmethod
    def _control_bounds(control: BaseWrapper) -> tuple[int, int, int, int] | None:
        try:
            rectangle = control.rectangle()
            return (
                rectangle.left,
                rectangle.top,
                rectangle.right,
                rectangle.bottom,
            )
        except Exception:
            return None

    @classmethod
    def _control_token(cls, control: BaseWrapper, *, kind: str) -> str:
        try:
            runtime_id = getattr(control.element_info, "runtime_id", None)
            if runtime_id:
                return f"{kind}:runtime:" + ":".join(
                    str(part) for part in runtime_id
                )
        except Exception:
            pass
        bounds = cls._control_bounds(control)
        automation_id = getattr(control.element_info, "automation_id", "")
        control_type = getattr(control.element_info, "control_type", "")
        return f"{kind}:fallback:{control_type}:{automation_id}:{bounds}"

    @staticmethod
    def _is_visible(control: BaseWrapper) -> bool:
        try:
            return bool(control.is_visible())
        except Exception:
            return False

    @classmethod
    def _named_controls(
        cls,
        root: BaseWrapper,
        *,
        control_types: set[str],
        names: set[str],
        enter_documents: bool = True,
    ) -> list[BaseWrapper]:
        normalized_names = {name.casefold() for name in names}
        return [
            control
            for control in cls._walk_controls(
                root,
                enter_documents=enter_documents,
            )
            if cls._is_visible(control)
            and control.element_info.control_type in control_types
            and _normalize_ui_text(control.element_info.name).casefold()
            in normalized_names
        ]

    @classmethod
    def _history_document_roots(cls, container: BaseWrapper) -> list[BaseWrapper]:
        roots: list[BaseWrapper] = []
        for document in cls._find_article_documents(container):
            tabs = cls._named_controls(
                document,
                control_types={"Hyperlink", "TabItem"},
                names={"全部"},
            )
            if len(tabs) == 1:
                roots.append(document)
        return roots

    @classmethod
    def _article_document_roots(cls, container: BaseWrapper) -> list[BaseWrapper]:
        roots: list[BaseWrapper] = []
        history_roots = {id(root) for root in cls._history_document_roots(container)}
        for document in cls._find_article_documents(container):
            if id(document) in history_roots:
                continue
            header_controls = cls._read_document_header_controls(document)
            accounts = [
                control
                for control in header_controls
                if control.element_info.automation_id == "js_name"
                and cls._is_visible(control)
            ]
            has_date = any(
                PUBLISHED_AT_PATTERN.fullmatch(
                    _normalize_ui_text(control.element_info.name)
                )
                for control in header_controls
            )
            # 新版 WeChatAppEx 不再暴露 js_name，但会把完整文章标题写在
            # RootWebArea 名称上。历史页已由“全部”标签排除；发布时间和公众号
            # 仍需在后续 UIA / 本地 OCR 的双重读取中确认。
            if (len(accounts) == 1 and has_date) or _normalize_ui_text(
                document.element_info.name
            ):
                roots.append(document)
        return roots

    @classmethod
    def _embedded_pages(
        cls,
        main: BaseWrapper,
        *,
        kind: str,
    ) -> list[PageSession]:
        documents = (
            cls._history_document_roots(main)
            if kind == "history"
            else cls._article_document_roots(main)
        )
        return [
            PageSession(
                kind=kind,
                surface_kind="embedded",
                container=main,
                root=document,
                token=cls._control_token(document, kind=kind),
                owns_page=False,
            )
            for document in documents
        ]

    def find_main(self) -> BaseWrapper:
        candidates = [
            window
            for window in self._visible_windows()
            if window.window_text() == "微信"
            and _window_process_name(window) == MAIN_PROCESS_NAME
        ]
        return self._require_one(candidates, "微信主")

    def find_history(self) -> BaseWrapper:
        candidates = [
            window
            for window in self._visible_windows()
            if window.window_text() in HISTORY_TITLES
            and _window_process_name(window) == COMPANION_PROCESS_NAME
        ]
        return self._require_one(candidates, "历史消息")

    def list_history(self) -> list[BaseWrapper]:
        return [
            window
            for window in self._visible_windows()
            if window.window_text() in HISTORY_TITLES
            and _window_process_name(window) == COMPANION_PROCESS_NAME
        ]

    def find_article(self) -> BaseWrapper:
        candidates = [
            window
            for window in self._visible_windows()
            if window.window_text() == "微信"
            and _window_process_name(window) == COMPANION_PROCESS_NAME
        ]
        return self._require_one(candidates, "文章")

    def list_articles(self) -> list[BaseWrapper]:
        return [
            window
            for window in self._visible_windows()
            if window.window_text() == "微信"
            and _window_process_name(window) == COMPANION_PROCESS_NAME
        ]

    def list_companion_windows(self) -> list[BaseWrapper]:
        """返回所有微信文章承载窗口，页面类型由内容契约而非标题决定。"""

        return [
            window
            for window in self._visible_windows()
            if _window_process_name(window) == COMPANION_PROCESS_NAME
        ]

    def find_active_history_page(
        self,
        main: BaseWrapper,
        *,
        local_contract_detector: Callable[[BaseWrapper], bool] | None = None,
    ) -> PageSession:
        """识别当前唯一历史页，不假定它位于独立窗口。"""

        candidates: list[PageSession] = []
        for window in self.list_companion_windows():
            if len(self._history_document_roots(window)) == 1 or (
                local_contract_detector is not None
                and local_contract_detector(window)
            ):
                candidates.append(
                    PageSession(
                        kind="history",
                        surface_kind="top_level",
                        container=window,
                        root=window,
                        token=f"history:handle:{window.handle}",
                        owns_page=False,
                    )
                )
        candidates.extend(self._embedded_pages(main, kind="history"))
        if len(candidates) != 1:
            raise WeChatWindowError(
                "当前可确认的历史页面数量应为 1，"
                f"实际为 {len(candidates)}"
            )
        return candidates[0]

    def find_active_article_page(self, main: BaseWrapper) -> PageSession:
        """识别当前唯一文章页，不假定文章创建了新窗口。"""

        candidates: list[PageSession] = []
        for window in self.list_companion_windows():
            roots = self._article_document_roots(window)
            if len(roots) == 1:
                candidates.append(
                    PageSession(
                        kind="article",
                        surface_kind="top_level",
                        container=window,
                        root=roots[0],
                        token=f"article:handle:{window.handle}",
                        owns_page=False,
                    )
                )
        candidates.extend(self._embedded_pages(main, kind="article"))
        unique = {
            (page.handle, page.token): page
            for page in candidates
        }
        if len(unique) != 1:
            raise WeChatWindowError(
                "当前可确认的文章页面数量应为 1，"
                f"实际为 {len(unique)}"
            )
        return next(iter(unique.values()))

    def temporary_handles(self) -> set[int]:
        return {window.handle for window in self.list_companion_windows()}

    def snapshot_pages(self, main: BaseWrapper) -> PageSnapshot:
        """记录一次动作前的可见页面，不读取文章正文。"""

        return PageSnapshot(
            history_handles=frozenset(window.handle for window in self.list_history()),
            # 新版独立历史页和文章页都可能显示为“微信”，不能以窗口标题
            # 预先分类。快照保存全部伴随窗口，后续由当前内容契约区分。
            article_handles=frozenset(
                window.handle for window in self.list_companion_windows()
            ),
            embedded_history_tokens=frozenset(
                page.token for page in self._embedded_pages(main, kind="history")
            ),
            embedded_article_tokens=frozenset(
                page.token for page in self._embedded_pages(main, kind="article")
            ),
        )

    def wait_for_history_page(
        self,
        *,
        main: BaseWrapper,
        previous: PageSnapshot,
        local_contract_detector: Callable[[BaseWrapper], bool] | None = None,
        timeout_seconds: float = 10.0,
    ) -> PageSession:
        """确认本次点击产生的历史页，顶层窗口和右侧页面逐次同等检测。"""

        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            candidates: list[PageSession] = []
            for window in self.list_companion_windows():
                roots = self._history_document_roots(window)
                if window.handle in previous.top_level_handles:
                    continue
                if len(roots) == 1 or (
                    local_contract_detector is not None
                    and local_contract_detector(window)
                ):
                    candidates.append(
                        PageSession(
                            kind="history",
                            surface_kind="top_level",
                            container=window,
                            root=window,
                            token=f"history:handle:{window.handle}",
                            owns_page=True,
                        )
                    )
            for page in self._embedded_pages(main, kind="history"):
                if page.token in previous.embedded_history_tokens:
                    continue
                root_identity = page.token.split(":", 1)[1]
                if root_identity in previous.embedded_root_identities:
                    raise WeChatWindowError(
                        "page_ownership_ambiguous：历史页复用了运行前已有的页面内容根"
                    )
                page.owns_page = True
                candidates.append(page)
            if len(candidates) == 1:
                return candidates[0]
            if len(candidates) > 1:
                raise WeChatWindowError(
                    "page_ownership_ambiguous：点击后同时出现多个可确认的历史页面"
                )
            time.sleep(0.2)
        raise WeChatWindowError(
            "ui_contract_unrecognized：点击后没有确认顶层或右侧历史页面"
        )

    def wait_for_article_page(
        self,
        *,
        main: BaseWrapper,
        history: PageSession,
        previous: PageSnapshot,
        timeout_seconds: float = 6.0,
    ) -> PageSession:
        """等待文章页契约成立，不要求窗口句柄发生变化。"""

        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            candidates: list[PageSession] = []
            for window in self.list_companion_windows():
                # 独立历史标签可能原地变成文章标签。此时句柄虽然刚进入
                # article 列表，却仍属于历史容器，必须走下方“同容器跳转”。
                if window.handle == history.handle:
                    continue
                roots = self._article_document_roots(window)
                if len(roots) != 1:
                    continue
                if window.handle not in previous.top_level_handles:
                    candidates.append(
                        PageSession(
                            kind="article",
                            surface_kind="top_level",
                            container=window,
                            root=roots[0],
                            token=f"article:handle:{window.handle}",
                            owns_page=True,
                        )
                    )

            containers = [history.container]
            if history.container.handle != main.handle:
                containers.append(main)
            seen_container_handles: set[int] = set()
            for container in containers:
                if container.handle in seen_container_handles:
                    continue
                seen_container_handles.add(container.handle)
                same_container = container.handle == history.handle
                if same_container and history.surface_kind == "top_level":
                    history_still_visible = bool(
                        self._history_document_roots(container)
                    )
                elif same_container:
                    history_still_visible = any(
                        page.token == history.token
                        for page in self._embedded_pages(container, kind="history")
                    )
                else:
                    history_still_visible = False
                for root in self._article_document_roots(container):
                    token = self._control_token(root, kind="article")
                    root_identity = token.split(":", 1)[1]
                    is_same_container_transition = (
                        same_container and not history_still_visible
                    )
                    is_new_embedded_page = (
                        root_identity not in previous.embedded_root_identities
                    )
                    if not is_same_container_transition and not is_new_embedded_page:
                        continue
                    candidates.append(
                        PageSession(
                            kind="article",
                            surface_kind=(
                                history.surface_kind
                                if is_same_container_transition
                                else "embedded"
                            ),
                            container=container,
                            root=root,
                            token=token,
                            owns_page=(
                                is_new_embedded_page
                                and not is_same_container_transition
                            ),
                        )
                    )

            unique: dict[tuple[int, str], PageSession] = {
                (page.handle, page.token): page for page in candidates
            }
            candidates = list(unique.values())
            if len(candidates) == 1:
                return candidates[0]
            if len(candidates) > 1:
                raise WeChatWindowError(
                    "page_ownership_ambiguous：点击卡片后同时出现多个文章页面"
                )
            time.sleep(0.2)
        raise WeChatWindowError(
            "ui_contract_unrecognized：点击卡片后没有确认文章页面"
        )

    def assert_no_preexisting_temporary_windows(self) -> None:
        """不能通过关闭用户已有窗口来替自动化消除歧义。"""

        history_count = len(self.list_history())
        article_count = len(self.list_articles())
        if history_count or article_count:
            raise WeChatWindowError(
                "preexisting_window_conflict：运行前已有"
                f"历史窗口 {history_count} 个、文章窗口 {article_count} 个；"
                "程序不会自动关闭"
            )

    def wait_for_history(self, timeout_seconds: float = 6.0) -> BaseWrapper:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            windows = self.list_history()
            if len(windows) == 1:
                return windows[0]
            if len(windows) > 1:
                raise WeChatWindowError("出现多个历史消息窗口")
            time.sleep(0.2)
        raise WeChatWindowError("点击后没有出现历史消息窗口")

    def wait_for_new_history(
        self,
        *,
        previous_handles: set[int],
        timeout_seconds: float = 6.0,
    ) -> BaseWrapper:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            new_windows = [
                window
                for window in self.list_history()
                if window.handle not in previous_handles
            ]
            if len(new_windows) == 1:
                return new_windows[0]
            if len(new_windows) > 1:
                raise WeChatWindowError("一次点击出现多个新的历史消息窗口")
            time.sleep(0.2)
        raise WeChatWindowError("点击后没有出现本次任务创建的历史消息窗口")

    def wait_for_article(self, timeout_seconds: float = 6.0) -> BaseWrapper:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            windows = self.list_articles()
            if len(windows) == 1:
                return windows[0]
            if len(windows) > 1:
                raise WeChatWindowError("出现多个文章窗口")
            time.sleep(0.2)
        raise WeChatWindowError("点击文章卡片后没有出现文章窗口")

    def wait_for_new_article(
        self,
        *,
        previous_handles: set[int],
        timeout_seconds: float = 6.0,
    ) -> BaseWrapper:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            new_windows = [
                window
                for window in self.list_articles()
                if window.handle not in previous_handles
            ]
            if len(new_windows) == 1:
                return new_windows[0]
            if len(new_windows) > 1:
                raise WeChatWindowError("一次点击出现多个新的文章窗口")
            time.sleep(0.2)
        raise WeChatWindowError("点击文章卡片后没有出现本次任务创建的文章窗口")

    @staticmethod
    def close_temporary(window: BaseWrapper) -> None:
        """只关闭自动化打开的历史/文章临时窗口，不关闭微信主窗口。"""

        handle = window.handle
        try:
            window.close()
        except Exception as error:
            raise WeChatWindowError("临时微信窗口关闭失败") from error

        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            visible_handles = {
                candidate.handle
                for candidate in Desktop(backend="uia").windows(visible_only=True)
            }
            if handle not in visible_handles:
                return
            time.sleep(0.1)
        raise WeChatWindowError("临时微信窗口关闭后仍然存在")

    @staticmethod
    def close_owned(window: BaseWrapper, *, owned_handles: set[int]) -> None:
        """只有任务登记过的句柄才允许关闭。"""

        if window.handle not in owned_handles:
            raise WeChatWindowError("拒绝关闭未登记为本次任务所有的微信窗口")
        WeChatWindows.close_temporary(window)
        owned_handles.discard(window.handle)

    def close_owned_page(
        self,
        page: PageSession,
        *,
        owned_handles: set[int],
        owned_tokens: set[str],
    ) -> None:
        """只关闭本次动作登记的页面，不把主窗口当作临时窗口。"""

        if not page.owns_page:
            raise WeChatWindowError("拒绝关闭未登记为本次任务所有的页面")
        if page.surface_kind == "top_level":
            self.close_owned(page.container, owned_handles=owned_handles)
            return
        if page.token not in owned_tokens:
            raise WeChatWindowError("拒绝关闭未登记为本次任务所有的右侧页面")

        current_tokens = {
            candidate.token
            for candidate in self._embedded_pages(page.container, kind=page.kind)
        }
        if page.token not in current_tokens:
            raise WeChatWindowError("本次登记的右侧页面已不再是当前可确认页面")
        close_buttons = self._page_named_controls(
            page,
            control_type="Button",
            name="关闭",
        )
        close_buttons.extend(
            self._page_named_controls(
                page,
                control_type="Button",
                name="关闭标签页",
            )
        )
        unique = {id(control): control for control in close_buttons}
        close_buttons = list(unique.values())
        if len(close_buttons) != 1:
            raise WeChatWindowError(
                f"右侧页面没有唯一可确认的关闭控件，实际 {len(close_buttons)} 个"
            )
        self._check_escape()
        try:
            close_buttons[0].click_input()
        except Exception as error:
            raise WeChatWindowError("右侧页面关闭控件点击失败") from error

        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            current_tokens = {
                candidate.token
                for candidate in self._embedded_pages(page.container, kind=page.kind)
            }
            if page.token not in current_tokens:
                owned_tokens.discard(page.token)
                return
            time.sleep(0.2)
        raise WeChatWindowError("右侧页面关闭后仍然存在")

    def return_to_history(
        self,
        *,
        article: PageSession,
        history: PageSession,
        owned_handles: set[int],
        owned_tokens: set[str],
        local_contract_detector: Callable[[BaseWrapper], bool] | None = None,
        timeout_seconds: float = 6.0,
    ) -> None:
        """关闭新建文章页，或让同一容器返回历史页并重新确认契约。"""

        if article.owns_page:
            self.close_owned_page(
                article,
                owned_handles=owned_handles,
                owned_tokens=owned_tokens,
            )
            self.focus(history)
            return

        if article.surface_kind == "top_level" and article.handle == history.handle:
            try:
                self.close_current_browser_tab(article)
            except WeChatWindowError as error:
                # 没有可访问的标签关闭控件时，保留旧版同页“后退”兼容路径；
                # 多个候选仍属于歧义，不能为了兼容继续猜测点击。
                if "实际为 0" not in str(error):
                    raise
            else:
                deadline = time.monotonic() + timeout_seconds
                while time.monotonic() < deadline:
                    if self._history_document_roots(history.container) or (
                        local_contract_detector is not None
                        and local_contract_detector(history.container)
                    ):
                        self.focus(history)
                        return
                    time.sleep(0.2)
                raise WeChatWindowError("关闭文章标签后没有重新确认历史页面")

        back_names = ("返回", "后退", "Back", "Go back")
        back_buttons: list[BaseWrapper] = []
        for name in back_names:
            back_buttons.extend(
                self._page_named_controls(
                    article,
                    control_type="Button",
                    name=name,
                )
            )
        # 新版 WeChatAppEx 的浏览器外壳会把后退按钮暴露为一整句可访问
        # 说明，例如“点按该按钮可后退，点按上下文菜单可查看历史记录”。
        # 该名称不是稳定文案，因此仅在当前文章页面的外壳内按动作关键词补充匹配；
        # 多个候选仍按歧义处理，绝不按坐标猜测。
        for name in ("后退", "back"):
            back_buttons.extend(
                self._page_named_controls(
                    article,
                    control_type="Button",
                    name=name,
                    name_contains=True,
                )
            )
        unique = {id(control): control for control in back_buttons}
        back_buttons = list(unique.values())
        if len(back_buttons) != 1:
            raise WeChatWindowError(
                f"同页文章没有唯一可确认的返回控件，实际 {len(back_buttons)} 个"
            )
        self._check_escape()
        try:
            back_buttons[0].click_input()
        except Exception as error:
            raise WeChatWindowError("文章返回控件点击失败") from error

        previous_token = history.token
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if history.surface_kind == "top_level":
                if self._history_document_roots(history.container) or (
                    local_contract_detector is not None
                    and local_contract_detector(history.container)
                ):
                    self.focus(history)
                    return
            else:
                pages = self._embedded_pages(history.container, kind="history")
                if len(pages) == 1:
                    current = pages[0]
                    history.root = current.root
                    history.token = current.token
                    history.last_bounds = None
                    if previous_token in owned_tokens:
                        owned_tokens.discard(previous_token)
                        owned_tokens.add(current.token)
                    self.focus(history)
                    return
            time.sleep(0.2)
        raise WeChatWindowError("文章返回后没有重新确认历史页面")

    def close_current_browser_tab(self, page: PageSession) -> None:
        """关闭当前顶层浏览器标签，不触碰系统窗口关闭按钮。"""

        if page.surface_kind != "top_level":
            raise WeChatWindowError("嵌入页面不能使用顶层标签关闭动作")
        container_bounds = self._control_bounds(page.container)
        if container_bounds is None:
            raise WeChatWindowError("无法读取当前顶层页面边界")
        width = container_bounds[2] - container_bounds[0]
        # 系统关闭按钮贴在窗口最右侧；浏览器标签关闭按钮位于标签栏内侧。
        # 阈值由本次窗口宽度计算，窗口缩放后不复用旧位置。
        right_guard = max(64, width // 12)
        candidates: list[BaseWrapper] = []
        for control in self._page_named_controls(
            page,
            control_type="Button",
            name="关闭",
        ):
            bounds = self._control_bounds(control)
            if bounds is None:
                continue
            try:
                if not control.is_enabled():
                    continue
            except Exception:
                continue
            if bounds[2] < container_bounds[2] - right_guard:
                candidates.append(control)
        if len(candidates) != 1:
            raise WeChatWindowError(
                f"当前文章标签关闭控件应唯一，实际为 {len(candidates)}"
            )
        self._check_escape()
        try:
            candidates[0].click_input()
        except Exception as error:
            raise WeChatWindowError("当前文章标签关闭控件点击失败") from error

    @staticmethod
    def focus(window: BaseWrapper | PageSession) -> None:
        target = window.container if isinstance(window, PageSession) else window
        try:
            target.set_focus()
        except Exception as error:
            raise WeChatWindowError("无法把微信窗口切换到前台") from error
        time.sleep(0.2)

    def capture(self, window: BaseWrapper | PageSession) -> Image.Image:
        """截图前先移开鼠标，保证 OCR 读取的是没有指针遮挡的界面。"""

        # 截图会用于通讯录、资料页和历史消息页的 OCR。不能依赖调用方记得
        # 单独移开指针，否则重试或恢复路径很容易遗漏这个前置条件。
        target = window.container if isinstance(window, PageSession) else window
        self.park_pointer(target)
        try:
            image = target.capture_as_image().convert("RGB")
            if not isinstance(window, PageSession) or window.surface_kind == "top_level":
                return image
            bounds = self._control_bounds(window.root)
            if bounds is None:
                raise WeChatWindowError("无法读取嵌入页面内容边界")
            target_bounds = self._control_bounds(target)
            if target_bounds is None:
                raise WeChatWindowError("无法读取微信主窗口边界")
            crop = (
                max(0, bounds[0] - target_bounds[0]),
                max(0, bounds[1] - target_bounds[1]),
                min(image.width, bounds[2] - target_bounds[0]),
                min(image.height, bounds[3] - target_bounds[1]),
            )
            if crop[2] <= crop[0] or crop[3] <= crop[1]:
                raise WeChatWindowError("嵌入页面内容边界无效")
            window.last_bounds = bounds
            return image.crop(crop)
        except Exception as error:
            if isinstance(error, WeChatWindowError):
                raise
            raise WeChatWindowError("无法截取微信窗口") from error

    @staticmethod
    def _check_escape() -> None:
        # 用户按住 Esc 时，在下一次输入前停止，作为本地紧急中止方式。
        if win32api.GetAsyncKeyState(win32con.VK_ESCAPE) & 0x8000:
            raise WeChatWindowError("检测到 Esc，已停止界面操作")

    def click_relative(
        self,
        window: BaseWrapper | PageSession,
        *,
        x: int,
        y: int,
        expected_image_size: tuple[int, int] | None = None,
    ) -> None:
        self._check_escape()
        self.focus(window)
        target = window.container if isinstance(window, PageSession) else window
        rectangle = target.rectangle()
        if isinstance(window, PageSession) and window.surface_kind == "embedded":
            bounds = self._control_bounds(window.root)
            if bounds is None:
                raise WeChatWindowError("无法重新确认嵌入页面边界")
            if window.last_bounds is not None and bounds != window.last_bounds:
                raise WeChatWindowError(
                    "page_geometry_changed：截图后嵌入页面发生变化，必须重新识别"
                )
            actual_size = (bounds[2] - bounds[0], bounds[3] - bounds[1])
        else:
            bounds = None
            actual_size = (rectangle.width(), rectangle.height())
        if expected_image_size is not None and actual_size != expected_image_size:
            raise WeChatWindowError(
                "window_geometry_changed：截图后窗口尺寸发生变化，必须重新识别坐标"
            )
        try:
            if bounds is None:
                target.click_input(coords=(x, y))
            else:
                target.click_input(
                    coords=(
                        bounds[0] - rectangle.left + x,
                        bounds[1] - rectangle.top + y,
                    )
                )
        except Exception as error:
            if isinstance(error, WeChatWindowError):
                raise
            raise WeChatWindowError("微信坐标点击失败，界面状态未知") from error

    def scroll_relative(
        self,
        window: BaseWrapper | PageSession,
        *,
        x: int,
        y: int,
        wheel_dist: int,
        expected_image_size: tuple[int, int] | None = None,
    ) -> None:
        self._check_escape()
        self.focus(window)
        target = window.container if isinstance(window, PageSession) else window
        rectangle = target.rectangle()
        if isinstance(window, PageSession) and window.surface_kind == "embedded":
            bounds = self._control_bounds(window.root)
            if bounds is None:
                raise WeChatWindowError("无法重新确认嵌入页面边界")
            if window.last_bounds is not None and bounds != window.last_bounds:
                raise WeChatWindowError(
                    "page_geometry_changed：截图后嵌入页面发生变化，必须重新识别"
                )
            actual_size = (bounds[2] - bounds[0], bounds[3] - bounds[1])
            screen_left, screen_top = bounds[0], bounds[1]
        else:
            actual_size = (rectangle.width(), rectangle.height())
            screen_left, screen_top = rectangle.left, rectangle.top
        if expected_image_size is not None and actual_size != expected_image_size:
            raise WeChatWindowError(
                "window_geometry_changed：截图后窗口尺寸发生变化，必须重新识别列表"
            )
        try:
            mouse.scroll(
                coords=(screen_left + x, screen_top + y),
                wheel_dist=wheel_dist,
            )
            # 滚轮后指针会停在列表文字或文章卡片上，现场紫色指针曾遮住 OCR
            # 字符。移到窗口标题栏中央，只移动不点击，不改变当前列表选择。
            mouse.move(
                coords=(
                    rectangle.left + rectangle.width() // 2,
                    rectangle.top + 12,
                )
            )
        except Exception as error:
            raise WeChatWindowError("微信列表滚动失败，界面状态未知") from error

    def park_pointer(self, window: BaseWrapper) -> None:
        """把指针移出内容区，避免截图 OCR 被鼠标图形遮挡。"""

        self._check_escape()
        rectangle = window.rectangle()
        try:
            mouse.move(
                coords=(
                    rectangle.left + rectangle.width() // 2,
                    rectangle.top + 12,
                )
            )
        except Exception as error:
            raise WeChatWindowError("无法把鼠标移出微信内容区") from error

    def ensure_history_tab(
        self,
        window: BaseWrapper | PageSession,
        *,
        label: str,
    ) -> str:
        """只在标签明确未选中时点击，避免重复刷新当前“全部”页。

        当前微信把这些标签暴露成 Hyperlink；部分版本不提供 SelectionItem
        状态。新打开的历史窗口在当前已验收版本默认位于“全部”，因此状态
        不可读时保留默认页面并返回诊断状态，而不是为了保险无条件再点一次。
        """

        root = window.root if isinstance(window, PageSession) else window
        controls = self._find_document_controls(
            root,
            control_type="Hyperlink",
            name=label,
        )
        if len(controls) != 1:
            if not controls:
                # 部分新版独立历史页只暴露浏览器外壳，标签文字不进入 UIA。
                # 调用方已经以本地时间线结构确认历史页时，按新打开页面默认
                # 位于“全部”视图的已验证行为继续，不能凭坐标重复点击标签。
                return "selection_control_unavailable"
            raise WeChatWindowError(
                f"没有唯一找到历史消息“{label}”标签，实际 {len(controls)} 个"
            )
        control = controls[0]
        try:
            selected = bool(control.is_selected())
        except NoPatternInterfaceError:
            return "selection_state_unavailable"
        if selected:
            return "already_selected"

        self._check_escape()
        self.focus(window)
        try:
            control.click_input()
        except Exception as error:
            raise WeChatWindowError(f"历史消息“{label}”标签无法点击") from error
        return "selected"

    def read_history_date_labels(
        self,
        window: BaseWrapper | PageSession,
    ) -> tuple[str, ...]:
        """为截图 OCR 失败时提供只读日期边界证据。"""

        root = window.root if isinstance(window, PageSession) else window
        return self._read_history_date_labels(root)

    def wait_for_stable_history(
        self,
        *,
        history: BaseWrapper | PageSession | None = None,
        structure_reader: Callable[[Image.Image], str] | None = None,
        minimum_seconds: float = 10.0,
        maximum_seconds: float = 20.0,
    ) -> tuple[BaseWrapper | PageSession, Image.Image, float]:
        started_at = time.monotonic()
        history = history or self.find_history()
        self.focus(history)
        previous_signature: str | None = None
        stable_observations = 0

        while True:
            elapsed = time.monotonic() - started_at
            current = self.capture(history)
            signature = (
                structure_reader(current)
                if structure_reader is not None
                else hashlib.sha256(current.convert("L").tobytes()).hexdigest()
            )
            if previous_signature is not None and signature == previous_signature:
                stable_observations += 1
            else:
                stable_observations = 0

            if elapsed >= minimum_seconds and stable_observations >= 2:
                return history, current, elapsed
            if elapsed >= maximum_seconds:
                raise WeChatWindowError("历史消息等待 20 秒后仍未稳定")

            previous_signature = signature
            time.sleep(1.0)

    def read_article_metadata(
        self,
        window: BaseWrapper | PageSession,
    ) -> ArticleWindowMetadata:
        """只读取文章顶部字段，遇到正文节点立即停止继续枚举。"""

        root = window.root if isinstance(window, PageSession) else window
        try:
            documents = (
                [root]
                if root.element_info.control_type == "Document"
                else self._find_article_documents(root)
            )
            candidates: list[tuple[BaseWrapper, list[BaseWrapper], str]] = []
            for candidate in documents:
                header_controls = self._read_document_header_controls(candidate)
                account_buttons = [
                    control
                    for control in header_controls
                    if control.element_info.automation_id == "js_name"
                    and control.is_visible()
                ]
                if len(account_buttons) == 1:
                    candidates.append(
                        (
                            candidate,
                            header_controls,
                            _normalize_ui_text(account_buttons[0].element_info.name),
                        )
                    )
            if len(candidates) != 1:
                raise WeChatWindowError(
                    f"没有唯一找到当前文章顶部文档控件，实际 {len(candidates)} 个"
                )
            document, document_children, account = candidates[0]

            # window_text() 会返回整篇正文；element_info.name 才是文档标题。
            title = _normalize_ui_text(document.element_info.name)
        except WeChatWindowError:
            raise
        except Exception as error:
            raise WeChatWindowError("文章窗口缺少标题或公众号字段") from error

        published_at = ""
        try:
            for child in document_children:
                value = _normalize_ui_text(child.element_info.name)
                if PUBLISHED_AT_PATTERN.fullmatch(value):
                    published_at = value
                    break
        except Exception as error:
            raise WeChatWindowError("文章窗口发布时间读取失败") from error

        if not title or not account or not published_at:
            raise WeChatWindowError("文章顶部元数据不完整")
        return ArticleWindowMetadata(title, account, published_at)

    def read_article_document_title(
        self,
        window: BaseWrapper | PageSession,
    ) -> str:
        """读取新版 RootWebArea 标题，不能据此单独确认文章元数据。"""

        root = window.root if isinstance(window, PageSession) else window
        try:
            documents = (
                [root]
                if root.element_info.control_type == "Document"
                else self._article_document_roots(root)
            )
            if len(documents) != 1:
                raise WeChatWindowError(
                    f"没有唯一找到当前文章 RootWebArea，实际 {len(documents)} 个"
                )
            title = _normalize_ui_text(documents[0].element_info.name)
        except WeChatWindowError:
            raise
        except Exception as error:
            raise WeChatWindowError("文章 RootWebArea 标题读取失败") from error
        if not title:
            raise WeChatWindowError("文章 RootWebArea 标题为空")
        return title

    def wait_for_article_metadata(
        self,
        window: BaseWrapper | PageSession,
        *,
        minimum_seconds: float = 1.5,
        maximum_seconds: float = 15.0,
        local_metadata_reader: Callable[[Image.Image, str], ArticleWindowMetadata]
        | None = None,
    ) -> ArticleWindowMetadata:
        """等待新文章真正加载，避免读取到上一个标签页的短暂残影。"""

        started_at = time.monotonic()
        last_error: Exception | None = None
        last_valid: ArticleWindowMetadata | None = None
        recent_titles: list[str] = []
        recent_cores: list[tuple[str, str]] = []
        previous_core: tuple[str, str] | None = None
        stable_core_observations = 0

        while time.monotonic() - started_at < maximum_seconds:
            try:
                try:
                    current = self.read_article_metadata(window)
                except WeChatWindowError:
                    if local_metadata_reader is None:
                        raise
                    try:
                        image = self.capture(window)
                        try:
                            document_title = self.read_article_document_title(window)
                        except WeChatWindowError:
                            # 新版微信有时不暴露 RootWebArea。截图里的红框仍可
                            # 读取标题和时间，不能因缺少这个辅助控件中断复制链接。
                            document_title = ""
                        current = local_metadata_reader(image, document_title)
                    except WeChatWindowError:
                        raise
                    except Exception as error:
                        raise WeChatWindowError(
                            "新版文章顶部本地 OCR 读取失败"
                        ) from error
                last_valid = current
                current_core = (current.account_name, current.published_at)
                if current_core == previous_core:
                    stable_core_observations += 1
                else:
                    previous_core = current_core
                    stable_core_observations = 1
                if current_core not in recent_cores:
                    recent_cores.append(current_core)
                    recent_cores = recent_cores[-5:]
                if current.title and current.title not in recent_titles:
                    recent_titles.append(current.title[:80])
                    recent_titles = recent_titles[-5:]
                if (
                    time.monotonic() - started_at >= minimum_seconds
                    and stable_core_observations >= 2
                ):
                    return current
            except WeChatWindowError as error:
                last_error = error
                # 调用方已经通过“新窗口句柄”确认这不是上一篇文章的残影。现场
                # 观察到微信的辅助功能 Document 可能只短暂暴露一次，随后消失；
                # 同一个核心字段连续两次一致，才可把短暂消失视为已稳定；
                # 完整标题仍由 RootWebArea 和复制后的公开 URL 交叉校验。
                if (
                    last_valid is not None
                    and stable_core_observations >= 2
                    and time.monotonic() - started_at >= minimum_seconds
                ):
                    return last_valid
            time.sleep(0.4)

        if last_error is not None:
            raise WeChatWindowError("文章顶部等待 15 秒后仍未完整") from last_error
        raise WeChatWindowError(
            "文章顶部等待 15 秒后公众号或发布时间仍在变化；"
            f"期间核心样本={recent_cores}；标题样本={recent_titles}"
        )

    def _page_named_controls(
        self,
        page: PageSession,
        *,
        control_type: str,
        name: str,
        name_contains: bool = False,
    ) -> list[BaseWrapper]:
        controls = self._find_chrome_controls(
            page.container,
            control_type=control_type,
            name=name,
            name_contains=name_contains,
        )
        if page.surface_kind == "top_level":
            return controls
        page_bounds = self._control_bounds(page.root)
        if page_bounds is None:
            return []
        matches: list[BaseWrapper] = []
        for control in controls:
            bounds = self._control_bounds(control)
            if bounds is None:
                continue
            center_x = (bounds[0] + bounds[2]) // 2
            center_y = (bounds[1] + bounds[3]) // 2
            if (
                page_bounds[0] <= center_x <= page_bounds[2]
                and page_bounds[1] <= center_y <= page_bounds[3]
            ):
                matches.append(control)
        return matches

    def copy_article_url(
        self,
        window: BaseWrapper | PageSession,
        *,
        run_id: str,
        clipboard: ClipboardGuard | None = None,
    ) -> str:
        clipboard_guard = clipboard or ClipboardGuard()
        self._check_escape()
        self.focus(window)

        if isinstance(window, PageSession):
            find_controls = lambda control_type, name: self._page_named_controls(
                window,
                control_type=control_type,
                name=name,
            )
        else:
            find_controls = lambda control_type, name: self._find_chrome_controls(
                window,
                control_type=control_type,
                name=name,
            )

        copy_items = find_controls("MenuItem", "复制链接")
        if len(copy_items) != 1:
            try:
                # WeChatAppEx 的新版浏览器外壳把“更多”暴露为 Button；
                # 旧页面可能仍暴露为 MenuItem。两者都是当前页面外壳中的
                # 可访问控件，不能用坐标代替。
                more_items = find_controls("Button", "更多")
                if len(more_items) != 1:
                    more_items = find_controls("MenuItem", "更多")
                if len(more_items) != 1:
                    return self._copy_article_url_visually(
                        window,
                        run_id=run_id,
                        clipboard=clipboard_guard,
                    )
                more_items[0].click_input()
            except Exception as error:
                if isinstance(error, WeChatWindowError):
                    raise
                raise WeChatWindowError("文章“更多”菜单无法展开") from error

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            copy_items = find_controls("MenuItem", "复制链接")
            if len(copy_items) == 1:
                break
            time.sleep(0.1)
        if len(copy_items) != 1:
            raise WeChatWindowError("文章菜单展开后没有唯一找到“复制链接”")

        sentinel = clipboard_guard.arm(run_id)
        try:
            copy_items[0].click_input()
        except Exception as error:
            raise WeChatWindowError("“复制链接”点击失败") from error
        return clipboard_guard.wait_for_wechat_url(sentinel=sentinel)

    def _copy_article_url_visually(
        self,
        window: BaseWrapper | PageSession,
        *,
        run_id: str,
        clipboard: ClipboardGuard,
    ) -> str:
        """UIA 不暴露菜单时，以最新截图定位图标和菜单文案。"""

        reader = self._visual_article_menu_reader()
        try:
            menu_image = self.capture(window)
            more = reader.find_more_point(menu_image)
            self.click_relative(
                window,
                x=more.x,
                y=more.y,
                expected_image_size=menu_image.size,
            )
            time.sleep(0.15)
            popup_image = self.capture(window)
            copy = reader.find_copy_link_point(popup_image)
        except ArticleMenuReadError as error:
            raise WeChatWindowError(str(error)) from error

        sentinel = clipboard.arm(run_id)
        self.click_relative(
            window,
            x=copy.x,
            y=copy.y,
            expected_image_size=popup_image.size,
        )
        return clipboard.wait_for_wechat_url(sentinel=sentinel)
