"""把 PC 微信可见界面步骤组合成可恢复的 Discovery 扫描。"""

from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
import csv
import json
from pathlib import Path
import time
from typing import Callable

from rapidocr_onnxruntime import RapidOCR

from .article_screen_reader import ArticleScreenReader
from .article_identity import build_article_identity
from .forward_cursor import ForwardAccountCursor, ForwardCursorError
from .history_reader import (
    HistoryCard,
    HistoryPage,
    HistoryScreenReader,
    same_card_anchor,
)
from .run_log import RunEventLog
from .scan_state import (
    SCAN_POLICY_VERSION,
    SCAN_SCOPE_FULL,
    SCAN_SCOPE_RANGE,
    SCAN_SCOPE_UNTIL_ACCOUNT,
    STATE_VERSION,
    ScanState,
    ScanStateError,
    ScanStateStore,
)
from .screen_reader import (
    ContactsProbe,
    ContactsScreenReader,
    ScreenReadError,
    SelectedAccountProfile,
    VisibleAccountRow,
)
from .windows_adapter import (
    ArticleWindowMetadata,
    PageSession,
    WeChatWindowError,
    WeChatWindows,
)


# 中国自 1992 年起不使用夏令时。Windows Python 默认没有 IANA 时区库，
# 使用带明确名称的 UTC+08:00 可避免为一个固定偏移额外安装 tzdata。
CHINA_TIMEZONE = timezone(timedelta(hours=8), name="Asia/Shanghai")
MAX_ARTICLE_CARDS = 50
MAX_ACCOUNT_SECONDS = 240.0
SUCCESS_ACCOUNT_STATUSES = {"completed", "completed_no_update"}


@dataclass(frozen=True)
class DiscoveredArticle:
    title: str
    account_name: str
    published_at: str
    card_section: str
    card_date_label: str
    canonical_url: str
    url_hash: str
    identity_strategy: str
    is_today: bool
    status: str
    discovered_at: str
    error: str = ""


@dataclass(frozen=True)
class CardObservation:
    section: str
    date_label: str
    title: str
    card_type: str
    decision: str
    reason: str


@dataclass
class AccountDiscoveryResult:
    scan_run_id: str
    wechat_id: str
    display_name: str
    account_type: str = ""
    status: str = "running"
    observed_at: str = ""
    content_scope: str = "all"
    refresh_wait_seconds: float = 0.0
    retry_count: int = 0
    date_boundary_reached: bool = False
    stop_date_label: str = ""
    observations: list[CardObservation] = field(default_factory=list)
    articles: list[DiscoveredArticle] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    state_version: int = STATE_VERSION
    scan_policy_version: int = SCAN_POLICY_VERSION
    scan_mode: str = "today"
    business_date: str = ""


def _visible_account_keys(probe: ContactsProbe) -> tuple[str, ...]:
    """返回当前通讯录视口的账号行顺序。"""

    return tuple(row.visual_key for row in probe.visible_accounts)


def _visible_account_layout(probe: ContactsProbe) -> tuple[tuple[str, int], ...]:
    """返回账号行及纵向位置，用于识别“小步滚动但账号集合未变”。"""

    return tuple((row.visual_key, row.center_y) for row in probe.visible_accounts)


def _weak_owner_context_matches(
    *,
    state: ScanState,
    cursor: ForwardAccountCursor,
    probe: ContactsProbe,
) -> bool:
    """头像弱指纹变化时，用已确认通讯录锚点做同列表复核。

    头像裁剪不是登录账号身份。运行中滚动和页面重绘可能改变它；只有当
    当前视口仍包含至少两个已绑定微信号的账号行，或保留的重叠锚点连续
    出现时，才允许刷新弱指纹。账号总数由调用方单独校验。
    """

    visible_keys = tuple(
        cursor.key_aliases.get(row.visual_key, row.visual_key)
        for row in probe.visible_accounts
    )
    known_keys = set(state.row_signature_to_account_key.values())
    known_keys.update(cursor.key_aliases.values())
    known_keys.update(cursor.processed_keys)
    known_visible_count = sum(key in known_keys for key in visible_keys)
    if known_visible_count >= min(2, len(visible_keys)):
        return True

    anchors = tuple(cursor.last_visible_anchors)
    if not anchors:
        return False
    for width in (len(anchors), 1):
        for start in range(0, len(visible_keys) - width + 1):
            if visible_keys[start : start + width] == anchors[-width:]:
                return True
    return False


def _updated_no_new_scrolls(
    *,
    current_probe: ContactsProbe,
    next_probe: ContactsProbe,
    found_new_rows: bool,
    previous_count: int,
) -> int:
    """只有滚动后视口没有变化时，才累计“可能已到底”的次数。"""

    if found_new_rows or _visible_account_layout(next_probe) != _visible_account_layout(
        current_probe
    ):
        return 0
    return previous_count + 1


def _count_observed_accounts(state: ScanState) -> int:
    """按真实账号身份计数，同时保留尚未识别身份的可见行。

    同一个账号在被选中时可能因名称截断方式变化而产生多个视觉签名。视觉
    签名适合恢复滚动位置，但不能直接当作账号数量，否则会把一个账号重复
    计数。已经读取到微信号的行按微信号去重；尚未读取成功的行仍逐行计数，
    让失败不会被静默隐藏。
    """

    identified_accounts = set(state.row_signature_to_account_key.values())
    unidentified_signatures = set(state.observed_row_signatures).difference(
        state.row_signature_to_account_key
    )
    return len(identified_accounts) + len(unidentified_signatures)


def _processed_row_signatures_for_resume(state: ScanState) -> set[str]:
    """恢复全局中断时，只自动重试尚未读到身份的视觉行。

    已经读到微信号但历史页失败的账号，内部已经完成自己的重试。反复从
    顶部恢复时再次扫描它只会浪费时间；它继续保留为账号级失败，留给
    后续独立的失败恢复任务。
    """

    failed_keys = {
        str(item.get("account_key", "")) for item in state.failed_accounts
    }
    # 进程在 begin_account 之后中断时，不一定来得及把账号写入
    # failed_accounts。此类 running 账号必须在恢复遍历中重新遇到，不能按
    # 已经保存的行签名静默跳过。
    running_keys = {
        account_key
        for account_key, progress in state.account_progress.items()
        if str(progress.get("status", "")) == "running"
    }
    retry_signatures = {
        signature
        for signature in state.observed_row_signatures
        if f"visual:{signature}" in failed_keys
    }
    return {
        state.row_signature_to_account_key.get(signature, signature)
        for signature in state.observed_row_signatures
        if signature not in retry_signatures
        and state.row_signature_to_account_key.get(signature, "") not in failed_keys
        and state.row_signature_to_account_key.get(signature, "") not in running_keys
    }


def _top_rows_match_checkpoint(
    state: ScanState,
    current_probe: ContactsProbe,
    *,
    minimum_matches: int = 3,
) -> bool:
    """头像弱指纹变化时，用列表总数和顶部账号顺序做受限恢复确认。"""

    current_keys = [row.visual_key for row in current_probe.visible_accounts]
    checkpoint_keys = state.initial_visible_row_signatures
    comparison_count = min(len(current_keys), len(checkpoint_keys), 5)
    if (
        state.expected_account_count != current_probe.expected_account_count
        or comparison_count < minimum_matches
    ):
        return False
    return sum(
        checkpoint_keys[index] == current_keys[index]
        for index in range(comparison_count)
    ) >= minimum_matches


def _write_user_friendly_outputs(
    run_dir: Path,
    today_articles: list[dict[str, object]],
) -> tuple[Path, Path]:
    """写出无需理解 JSON 也能直接复制或用 Excel 打开的今日结果。"""

    run_dir.mkdir(parents=True, exist_ok=True)
    urls_path = run_dir / "today_urls.txt"
    csv_path = run_dir / "today_articles.csv"

    urls_path.write_text(
        "".join(f"{article['canonical_url']}\n" for article in today_articles),
        encoding="utf-8",
    )

    # utf-8-sig 带 BOM，Windows Excel 直接双击时更容易正确显示中文。
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["公众号", "标题", "发布时间", "URL"],
            lineterminator="\n",
        )
        writer.writeheader()
        for article in today_articles:
            writer.writerow(
                {
                    "公众号": article["account_name"],
                    "标题": article["title"],
                    "发布时间": article["published_at"],
                    "URL": article["canonical_url"],
                }
            )

    return urls_path, csv_path


def _write_coverage_gap_evidence(
    run_dir: Path,
    *,
    state: ScanState,
    failed_accounts: list[dict[str, object]],
    unresolved_visual_rows: list[dict[str, object]],
) -> Path:
    """写入仅供复盘的账号行证据，不参与文章结果或 Hermes 交接。"""

    rows = []
    for signature, evidence in state.visual_row_evidence.items():
        item = dict(evidence)
        item.setdefault("visual_key", signature)
        if signature in state.row_signature_to_account_key:
            item.setdefault("identity_status", "identified")
            item.setdefault("account_key", state.row_signature_to_account_key[signature])
        rows.append(item)
    identified_count = len(set(state.row_signature_to_account_key.values()))
    payload = {
        "schema_version": 1,
        "evidence_type": "coverage_gap",
        "scan_run_id": state.run_id,
        "business_date": state.business_date,
        "generated_at": _now_text(),
        "source": "runtime_visual_row_observations",
        "raw_results_unchanged": True,
        "expected_account_count": state.expected_account_count,
        "observed_account_row_count": _count_observed_accounts(state),
        "identified_account_count": identified_count,
        "identified_count_gap": max(0, state.expected_account_count - identified_count),
        "failed_accounts": failed_accounts,
        "unresolved_visual_rows": unresolved_visual_rows,
        "visual_row_evidence": rows,
        "limitations": [
            "视觉行证据不是微信账号身份；同一账号可能出现多个视觉签名。",
            "未保存资料页微信号的历史运行，不能从数量差额反推出具体品牌名称。",
        ],
    }
    path = run_dir / "coverage-gap-evidence.json"
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return path


def _now_text() -> str:
    return datetime.now(CHINA_TIMEZONE).isoformat(timespec="seconds")


def _business_date_text() -> str:
    return datetime.now(CHINA_TIMEZONE).date().isoformat()


def _normalize_for_compare(value: str) -> str:
    punctuation = "，。！？；：、,.!?;:｜|/\\《》「」『』[]【】()（） \t\r\n"
    return value.translate(str.maketrans("", "", punctuation)).casefold()


def _title_similarity(ocr_title: str, actual_title: str) -> float:
    return SequenceMatcher(
        None,
        _normalize_for_compare(ocr_title),
        _normalize_for_compare(actual_title),
    ).ratio()


def _account_names_match(first: str, second: str) -> bool:
    normalized_first = _normalize_for_compare(first)
    normalized_second = _normalize_for_compare(second)
    return bool(
        normalized_first
        and normalized_second
        and (
            normalized_first == normalized_second
            or normalized_first in normalized_second
            or normalized_second in normalized_first
        )
    )


def _account_row_matches_profile(row_name: str, profile_name: str) -> bool:
    """兼容列表 OCR 中 `I/l/1` 的局部混淆，不放宽永久身份校验。"""

    if _account_names_match(row_name, profile_name):
        return True
    normalized_row = _normalize_for_compare(row_name)
    normalized_profile = _normalize_for_compare(profile_name)
    if min(len(normalized_row), len(normalized_profile)) < 3:
        return False
    ambiguous = str.maketrans({"i": "1", "l": "1"})
    folded_row = normalized_row.translate(ambiguous)
    folded_profile = normalized_profile.translate(ambiguous)
    return bool(
        folded_row
        and folded_profile
        and (
            folded_row == folded_profile
            or folded_row in folded_profile
            or folded_profile in folded_row
        )
    )


def _is_bounded_stop_target(observed_display_name: str, target_display_name: str) -> bool:
    """终点只能用资料页显示名称确认，不能使用通讯录行的模糊 OCR 结果。"""

    if not target_display_name:
        return False
    return _account_names_match(observed_display_name, target_display_name)


def _published_matches_business_date(value: str, business_date: str) -> bool:
    parsed = datetime.strptime(value, "%Y年%m月%d日 %H:%M").replace(
        tzinfo=CHINA_TIMEZONE
    )
    return parsed.date() == date.fromisoformat(business_date)


def _is_non_today_label(value: str) -> bool:
    return bool(value and value != "今天")


def _is_business_day_label(
    value: str,
    business_date: str,
    *,
    observed_date: date | None = None,
) -> bool:
    """将相对日期标签映射到任务启动时固定的业务日。"""

    current_date = observed_date or datetime.now(CHINA_TIMEZONE).date()
    target_date = date.fromisoformat(business_date)
    if value == "今天":
        return current_date == target_date
    if value == "昨天":
        return current_date - timedelta(days=1) == target_date
    return False


def _is_past_business_date_label(
    value: str,
    business_date: str,
    *,
    observed_date: date | None = None,
) -> bool:
    """只在明确越过固定业务日后停止，避免零点后把“今天”误作旧内容。"""

    current_date = observed_date or datetime.now(CHINA_TIMEZONE).date()
    target_date = date.fromisoformat(business_date)
    relative_dates = {
        "今天": current_date,
        "昨天": current_date - timedelta(days=1),
        "前天": current_date - timedelta(days=2),
    }
    if value in relative_dates:
        return relative_dates[value] < target_date
    return bool(value and not _is_business_day_label(value, business_date, observed_date=current_date))


def _validate_history_page_ready(page: HistoryPage) -> None:
    """标签由 UI Automation 校验；OCR 只判断内容区是否可读取。"""

    if page.has_loading_label:
        raise WeChatWindowError("历史消息稳定观察中仍显示“正在加载”")
    if not page.cards and not page.visible_date_labels and page.pinned_expand_point is None:
        raise WeChatWindowError("历史消息文字结构稳定但内容区为空")


def _history_page_from_uia_date_labels(labels: tuple[str, ...]) -> HistoryPage:
    """把可访问性树的日期标签转换为最小历史页结果。

    这个结果没有文章卡片，因而只能用于确认“今天”之前的明确日期边界；
    不能作为打开文章、复制 URL 或判断今天有更新的依据。
    """

    return HistoryPage(
        cards=(),
        pinned_expand_point=None,
        has_loading_label=False,
        visible_date_labels=labels,
        structure_signature="uia-date-boundary:" + "|".join(labels),
    )


def _terminal_account_result(
    results_by_id: dict[str, AccountDiscoveryResult],
    account_key: str,
) -> AccountDiscoveryResult | None:
    """返回本任务已经形成终态的账号结果。

    历史页失败已经在账号内部重试；同一账号因 OCR 行签名变化再次出现时，
    继续重扫只会重复点击和延长任务。只有进程中断时遗留的 running 结果
    可以重新执行。
    """

    result = results_by_id.get(account_key)
    if result is None or result.status not in SUCCESS_ACCOUNT_STATUSES:
        return None
    return result


def _merged_failed_accounts(
    *,
    results: list[AccountDiscoveryResult],
    state_failures: list[dict[str, object]],
) -> list[dict[str, object]]:
    """按微信号合并结果文件和断点中的失败，避免同一失败重复统计。"""

    merged: list[dict[str, object]] = []
    known_keys: set[str] = set()
    for result in results:
        if result.status in SUCCESS_ACCOUNT_STATUSES:
            continue
        account_key = result.wechat_id.casefold()
        known_keys.add(account_key)
        merged.append(
            {
                "wechat_id": result.wechat_id,
                "display_name": result.display_name,
                "status": result.status,
                "failures": result.failures,
            }
        )

    # 资料页完全无法读取时只有 visual:* 临时身份，因此必须保留断点记录。
    for failure in state_failures:
        account_key = str(failure.get("account_key", "")).casefold()
        if account_key and account_key not in known_keys:
            merged.append(dict(failure))
            known_keys.add(account_key)
    return merged


class DiscoveryRunner:
    """扫描通讯录全部账号，只在历史消息“全部”页发现今天文章。"""

    def __init__(
        self,
        *,
        data_dir: str | Path,
        progress: Callable[[str], None] | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.progress = progress or (lambda _message: None)
        self.windows = WeChatWindows()
        self.ocr = RapidOCR()
        self.contacts_reader = ContactsScreenReader(self.ocr)
        self.history_reader = HistoryScreenReader(self.ocr)
        self.article_reader = ArticleScreenReader(self.ocr)
        self.event_log: RunEventLog | None = None

    def _emit(self, message: str) -> None:
        # 进度输出属于旁路诊断，不能因为 Windows 控制台编码无法显示某个
        # 标题而中断已经进行中的文章处理。
        try:
            self.progress(message)
        except (OSError, ValueError, UnicodeError):
            return

    def _record_event(self, **kwargs) -> None:
        if self.event_log is not None:
            self.event_log.record(**kwargs)

    def _record_exception(self, **kwargs) -> None:
        if self.event_log is not None:
            self.event_log.record_exception(**kwargs)

    def _set_run_log(self, run_id: str) -> None:
        self.event_log = RunEventLog(
            self.data_dir / "runs" / run_id / "run-events.jsonl"
        )

    def _save_result(self, result: AccountDiscoveryResult) -> Path:
        run_dir = self.data_dir / "runs" / result.scan_run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        safe_id = "".join(
            character if character.isalnum() or character in "-_" else "_"
            for character in result.wechat_id
        )
        path = run_dir / f"account-{safe_id}.json"
        path.write_text(
            json.dumps(asdict(result), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return path

    def _save_debug_image(self, *, run_id: str, name: str, image) -> Path:
        """只在本机保存失败现场截图；不进入普通日志或 Hermes。"""

        safe_name = "".join(
            character if character.isalnum() or character in "-_" else "_"
            for character in name
        )
        path = self.data_dir / "runs" / run_id / f"debug-{safe_name}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        image.save(path)
        return path

    def _history_structure_signature(self, image) -> str:
        # Card-title OCR can vary while the page is already readable.  Keep the
        # refresh guard focused on load state and visible timeline structure;
        # full card parsing and date-boundary validation still happen afterwards.
        page = self.history_reader.analyze(image)
        cards = [
            (card.section, card.date_label, card.card_type)
            for card in page.cards
        ]
        return json.dumps(
            {
                "loading": page.has_loading_label,
                "dates": page.visible_date_labels,
                "pinned": page.pinned_expand_point is not None,
                "cards": cards,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )

    def _has_history_page_local_contract(self, window) -> bool:
        """UIA 未暴露内容根时，用本地时间线结构确认新建历史页。"""

        image = self.windows.capture(window)
        page = self.history_reader.analyze(image)
        return bool(page.cards or page.visible_date_labels or page.tab_points)

    def _close_owned_safely(
        self,
        page: PageSession,
        *,
        owned_handles: set[int],
        owned_tokens: set[str],
        account_key: str,
    ) -> None:
        try:
            self.windows.close_owned_page(
                page,
                owned_handles=owned_handles,
                owned_tokens=owned_tokens,
            )
        except Exception as error:
            self._record_exception(
                event="owned_page_close_failed",
                error=error,
                account_key=account_key,
                retryable=True,
                recovery_action="停止使用当前页面身份，等待人工处理残留临时页面",
            )
            raise

    @staticmethod
    def _page_is_registered(
        page: PageSession,
        *,
        owned_handles: set[int],
        owned_tokens: set[str],
    ) -> bool:
        if not page.owns_page:
            return False
        if page.surface_kind == "top_level":
            return page.handle in owned_handles
        return page.token in owned_tokens

    def _process_card(
        self,
        *,
        main,
        history,
        history_image_size: tuple[int, int],
        card: HistoryCard,
        run_id: str,
        business_date: str | None = None,
        expected_profile: SelectedAccountProfile,
        owned_handles: set[int],
        owned_tokens: set[str],
    ) -> DiscoveredArticle:
        article = None
        previous_pages = self.windows.snapshot_pages(main)
        try:
            self.windows.click_relative(
                history,
                x=card.click_x,
                y=card.click_y,
                expected_image_size=history_image_size,
            )
            article = self.windows.wait_for_article_page(
                main=main,
                history=history,
                previous=previous_pages,
            )
            if article.owns_page:
                if article.surface_kind == "top_level":
                    owned_handles.add(article.handle)
                else:
                    owned_tokens.add(article.token)
            self.windows.focus(article)
            def read_new_shell_metadata(image, title: str) -> ArticleWindowMetadata:
                header = self.article_reader.read(
                    image,
                    title=title,
                    expected_account_name=expected_profile.display_name,
                )
                return ArticleWindowMetadata(
                    title=header.title,
                    account_name=header.account_name,
                    published_at=header.published_at,
                )

            metadata: ArticleWindowMetadata = self.windows.wait_for_article_metadata(
                article,
                local_metadata_reader=read_new_shell_metadata,
            )

            if not _account_names_match(metadata.account_name, expected_profile.display_name):
                raise WeChatWindowError(
                    "文章页公众号与所选账号不一致："
                    f"资料页={expected_profile.display_name}；文章页={metadata.account_name}"
                )

            similarity = _title_similarity(card.ocr_title, metadata.title)
            title_note = ""
            if metadata.title and similarity < 0.55:
                # OCR 标题可能被截断或换行。新窗口、公众号和发布时间都匹配时，
                # 只记录标题低相似度，不能据此提前丢弃这张候选卡片。
                title_note = f"卡片 OCR 与完整标题相似度较低：{similarity:.2f}"
                self._record_event(
                    event="card_title_low_similarity",
                    severity="warning",
                    account_key=expected_profile.wechat_id.casefold(),
                    message=title_note,
                    details={"card_title": card.ocr_title[:80]},
                )

            self._emit(f"正在复制链接：{(metadata.title or card.ocr_title)[:40]}")
            raw_url = self.windows.copy_article_url(article, run_id=run_id)
            identity = build_article_identity(raw_url)

            is_today = _published_matches_business_date(
                metadata.published_at,
                business_date,
            )
            validation_status = "url_copied_ui_matched"
            validation_error = title_note
            final_title = metadata.title or card.ocr_title

            # Discovery 扫描只负责从正确的新文章窗口收集 URL。同步下载公开文章页
            # 在现场单篇耗时可超过一分钟，会阻塞后续账号并破坏 240 秒边界；公开
            # 页面或 Hermes 读取改为扫描完成后的独立步骤，不参与微信界面遍历。

            return DiscoveredArticle(
                title=(
                    card.ocr_title
                    if _normalize_for_compare(final_title)
                    in {"微信公众平台", "微信"}
                    else final_title
                ),
                account_name=metadata.account_name,
                published_at=metadata.published_at,
                card_section=card.section,
                card_date_label=card.date_label,
                canonical_url=identity.canonical_url,
                url_hash=identity.fingerprint,
                identity_strategy=identity.strategy,
                is_today=is_today,
                status=validation_status,
                discovered_at=_now_text(),
                error=validation_error,
            )
        finally:
            if article is not None:
                self.windows.return_to_history(
                    article=article,
                    history=history,
                    owned_handles=owned_handles,
                    owned_tokens=owned_tokens,
                )

    def _open_stable_history(
        self,
        *,
        main,
        profile: SelectedAccountProfile,
        main_image_size: tuple[int, int],
        owned_handles: set[int],
        owned_tokens: set[str],
        business_date: str | None = None,
    ) -> tuple[object, object, float, int, HistoryPage]:
        business_date = business_date or _business_date_text()
        last_error: Exception | None = None
        current_profile = profile
        current_size = main_image_size

        for attempt in range(3):
            history = None
            try:
                previous_pages = self.windows.snapshot_pages(main)
                clicked_at = time.monotonic()
                self.windows.click_relative(
                    main,
                    x=current_profile.history_button_x,
                    y=current_profile.history_button_y,
                    expected_image_size=current_size,
                )
                history = self.windows.wait_for_history_page(
                    main=main,
                    previous=previous_pages,
                    local_contract_detector=self._has_history_page_local_contract,
                    timeout_seconds=10.0,
                )
                if history.surface_kind == "top_level":
                    owned_handles.add(history.handle)
                else:
                    owned_tokens.add(history.token)

                # “全部”页是唯一发现视图；文章页现场验证会遗漏子文章。
                tab_deadline = time.monotonic() + 5.0
                while True:
                    try:
                        tab_status = self.windows.ensure_history_tab(
                            history, label="全部"
                        )
                        break
                    except WeChatWindowError:
                        if time.monotonic() >= tab_deadline:
                            raise
                        time.sleep(0.4)
                self._record_event(
                    event="history_tab_checked",
                    message="历史消息“全部”标签已确认",
                    account_key=profile.wechat_id.casefold(),
                    details={"tab_status": tab_status},
                )

                elapsed_before_stability = time.monotonic() - clicked_at
                history, image, _elapsed = self.windows.wait_for_stable_history(
                    history=history,
                    structure_reader=self._history_structure_signature,
                    # “点击后至少 10 秒 + 连续两次稳定”与最长 20 秒是同一
                    # 次打开的总预算。新版本地 OCR 单次识别接近 4 秒，若仍把
                    # 页面确认和稳定等待分别计满，会无意把一次打开延长到 30 秒。
                    minimum_seconds=max(0.0, 10.0 - elapsed_before_stability),
                    maximum_seconds=max(0.0, 20.0 - elapsed_before_stability),
                )
                elapsed = time.monotonic() - clicked_at
                page = self.history_reader.analyze(image)
                try:
                    _validate_history_page_ready(page)
                except WeChatWindowError:
                    # 某些服务号的卡片由独立渲染层显示，截图 OCR 会是空白，
                    # 但 Windows 可访问性树仍能暴露可见日期。只有明确看见
                    # 非今天日期时才允许结束 today 扫描，避免漏掉今天的文章。
                    uia_labels = self.windows.read_history_date_labels(history)
                    if not any(
                        _is_past_business_date_label(label, business_date)
                        for label in uia_labels
                    ):
                        raise
                    page = _history_page_from_uia_date_labels(uia_labels)
                    self._record_event(
                        event="history_uia_date_boundary_fallback",
                        severity="warning",
                        account_key=profile.wechat_id.casefold(),
                        message="截图 OCR 未读到历史卡片，已由可访问性日期确认非今天边界",
                        details={"date_labels": list(uia_labels)},
                    )
                return history, image, elapsed, attempt, page
            except Exception as error:
                last_error = error
                self._record_exception(
                    event="history_open_or_refresh_failed",
                    error=error,
                    account_key=profile.wechat_id.casefold(),
                    retryable=attempt < 2,
                    recovery_action=(
                        "关闭本次创建的历史窗口并重新打开"
                        if attempt < 2
                        else "标记 needs_manual_recovery，等待人工检查网络或微信弹窗"
                    ),
                )
                if history is not None and self._page_is_registered(
                    history,
                    owned_handles=owned_handles,
                    owned_tokens=owned_tokens,
                ):
                    self._close_owned_safely(
                        history,
                        owned_handles=owned_handles,
                        owned_tokens=owned_tokens,
                        account_key=profile.wechat_id.casefold(),
                    )
                if attempt >= 2:
                    break
                current_profile, current_size = self._wait_for_selected_profile_redraw(
                    main=main,
                    expected_profile=profile,
                )

        raise WeChatWindowError("历史消息连续 3 次未能刷新到可读取状态") from last_error

    def _wait_for_selected_profile_redraw(
        self,
        *,
        main,
        expected_profile: SelectedAccountProfile,
    ) -> tuple[SelectedAccountProfile, tuple[int, int]]:
        """历史窗口关闭后，等待右侧资料页重新出现再执行下一次重试。

        现场压力测试表明，关闭历史窗口后立即截图会读到尚未重绘的主窗口，
        从而把计划中的第 2、3 次刷新重试提前终止。这里最多等待 4 秒，并
        用微信号确认仍是同一账号，不能复用可能属于其他账号的按钮坐标。
        """

        last_error: Exception | None = None
        for _attempt in range(8):
            time.sleep(0.5)
            self.windows.focus(main)
            refreshed_main = self.windows.capture(main)
            try:
                current_profile = self.contacts_reader.read_selected_profile(refreshed_main)
                if (
                    current_profile.wechat_id.casefold()
                    != expected_profile.wechat_id.casefold()
                ):
                    raise ScreenReadError("历史窗口关闭后选中的账号身份发生变化")
                return current_profile, refreshed_main.size
            except ScreenReadError as error:
                last_error = error

        raise WeChatWindowError("历史窗口关闭后 4 秒内资料页没有恢复") from last_error

    def _wait_after_history_action(self, history) -> tuple[object, object, float]:
        """滚动或文章关闭后等待历史时间线重新稳定。"""

        return self.windows.wait_for_stable_history(
            history=history,
            structure_reader=self._history_structure_signature,
            minimum_seconds=1.0,
            maximum_seconds=8.0,
        )

    @staticmethod
    def _record_today_pinned_exclusion(
        *,
        page: HistoryPage,
        result: AccountDiscoveryResult,
    ) -> None:
        """today 只记录置顶已排除，不点击、不展开，也不生成跨日签名。"""

        has_pinned = page.pinned_expand_point is not None or any(
            card.section == "pinned" for card in page.cards
        )
        if has_pinned:
            result.observations.append(
                CardObservation(
                    "pinned",
                    "",
                    "",
                    "article",
                    "skip",
                    "pinned_excluded_today_mode",
                )
            )

    def _append_article(
        self,
        *,
        result: AccountDiscoveryResult,
        article: DiscoveredArticle,
        seen_urls: set[str],
    ) -> None:
        if article.url_hash in seen_urls:
            article = replace(article, status="duplicate")
        else:
            seen_urls.add(article.url_hash)
        result.articles.append(article)

    def scan_selected_account(
        self,
        *,
        run_id: str,
        business_date: str | None = None,
        prior_url_hashes: set[str] | None = None,
    ) -> AccountDiscoveryResult:
        """扫描当前资料页选中的账号；不搜索品牌名称。"""

        business_date = business_date or _business_date_text()
        if self.event_log is None:
            self._set_run_log(run_id)
        main = self.windows.find_main()
        started_at = time.monotonic()
        owned_handles: set[int] = set()
        owned_tokens: set[str] = set()

        self.windows.focus(main)
        main_image = self.windows.capture(main)
        profile = self.contacts_reader.read_selected_profile(main_image)
        account_key = profile.wechat_id.casefold()
        result = AccountDiscoveryResult(
            scan_run_id=run_id,
            wechat_id=profile.wechat_id,
            display_name=profile.display_name,
            observed_at=_now_text(),
            business_date=business_date,
        )
        self._save_result(result)
        self._emit(f"开始扫描：{profile.display_name}（{profile.wechat_id}）")
        self._record_event(
            event="account_scan_started",
            message=f"开始扫描 {profile.display_name}",
            account_key=account_key,
        )

        history = None
        seen_urls = set(prior_url_hashes or ())
        try:
            self._emit("打开历史消息“全部”页，等待文字结构稳定")
            history, image, elapsed, retry_count, first_page = self._open_stable_history(
                main=main,
                profile=profile,
                main_image_size=main_image.size,
                business_date=business_date,
                owned_handles=owned_handles,
                owned_tokens=owned_tokens,
            )
            result.account_type = history.window_text()
            result.refresh_wait_seconds = round(elapsed, 1)
            result.retry_count = retry_count
            self._save_result(result)

            self._record_today_pinned_exclusion(page=first_page, result=result)
            self._save_result(result)

            known_cards: list[HistoryCard] = []
            completed_card_indexes: set[int] = set()
            failed_attempts: dict[int, int] = {}
            active_date_label = ""
            found_today = False
            no_change_scrolls = 0
            processed_count = 0
            pending_first_page: HistoryPage | None = first_page

            while processed_count < MAX_ARTICLE_CARDS:
                if time.monotonic() - started_at >= MAX_ACCOUNT_SECONDS:
                    result.failures.append("达到单账号 240 秒上限")
                    break

                if pending_first_page is not None:
                    page = pending_first_page
                    pending_first_page = None
                else:
                    page = self.history_reader.analyze(
                        image,
                        inherited_date_label=active_date_label,
                    )
                if page.has_loading_label:
                    _history, image, _elapsed = self._wait_after_history_action(history)
                    continue

                today_candidates: list[tuple[HistoryCard, int]] = []
                for card in page.cards:
                    if (
                        card.section != "timeline"
                        or not _is_business_day_label(card.date_label, business_date)
                    ):
                        continue
                    known_index = next(
                        (
                            index
                            for index, known_card in enumerate(known_cards)
                            if same_card_anchor(known_card, card)
                        ),
                        None,
                    )
                    if known_index is None:
                        known_cards.append(card)
                        known_index = len(known_cards) - 1
                    if card.card_type == "sticker":
                        if known_index not in completed_card_indexes:
                            # 贴图可带标题和阅读数，但不是公众号文章 URL。
                            # 记录后直接完成该卡片，不能反复打开并把它误记为
                            # “文章顶部加载失败”。
                            result.observations.append(
                                CardObservation(
                                    card.section,
                                    card.date_label,
                                    card.ocr_title,
                                    card.card_type,
                                    "skip",
                                    "sticker_grid_card_no_article_url",
                                )
                            )
                            completed_card_indexes.add(known_index)
                        continue
                    if (
                        known_index not in completed_card_indexes
                        # 第一轮只尝试一次。失败账号会在主扫描结束后进入一次
                        # 定向恢复遍历，避免在同一历史页反复开关、卡住整轮任务。
                        and failed_attempts.get(known_index, 0) < 1
                    ):
                        today_candidates.append((card, known_index))

                if today_candidates:
                    found_today = True
                    card, card_index = today_candidates[0]
                    processed_count += 1
                    result.observations.append(
                        CardObservation(
                            card.section,
                            card.date_label,
                            card.ocr_title,
                            card.card_type,
                            "open",
                            "today_article_candidate",
                        )
                    )
                    try:
                        article_result = self._process_card(
                            main=main,
                            history=history,
                            history_image_size=image.size,
                            card=card,
                            run_id=run_id,
                            business_date=business_date,
                            expected_profile=profile,
                            owned_handles=owned_handles,
                            owned_tokens=owned_tokens,
                        )
                    except Exception as error:
                        attempts = failed_attempts.get(card_index, 0) + 1
                        failed_attempts[card_index] = attempts
                        self._record_exception(
                            event="today_card_failed",
                            error=error,
                            account_key=account_key,
                            retryable=True,
                            recovery_action="首轮记录卡片失败；主扫描结束后仅补抓该账号一次",
                        )
                        if attempts >= 1:
                            completed_card_indexes.add(card_index)
                            result.failures.append(f"今天/{card.ocr_title[:30]}：{error}")
                        self._save_debug_image(
                            run_id=run_id,
                            name=f"history-card-failure-{processed_count}-{attempts}",
                            image=image,
                        )
                    else:
                        completed_card_indexes.add(card_index)
                        if not article_result.is_today:
                            result.failures.append(
                                "date_label_mismatch：历史页标为今天，文章页发布时间不属于业务日期"
                            )
                        self._append_article(
                            result=result,
                            article=article_result,
                            seen_urls=seen_urls,
                        )
                    image = self.windows.capture(history)
                    self._save_result(result)
                    continue

                visible_dates = list(page.visible_date_labels)
                if visible_dates:
                    # 画面中的日期按从上到下排列，最后一个是下次滚动继承的日期。
                    active_date_label = visible_dates[-1]

                past_business_labels = [
                    label
                    for label in visible_dates
                    if _is_past_business_date_label(label, business_date)
                ]
                if past_business_labels:
                    result.date_boundary_reached = True
                    result.stop_date_label = past_business_labels[0]
                    self._save_debug_image(
                        run_id=run_id,
                        name="history-date-boundary",
                        image=image,
                    )
                    break

                previous_signature = page.structure_signature
                self.windows.scroll_relative(
                    history,
                    x=image.width // 2,
                    y=image.height * 3 // 4,
                    wheel_dist=-5,
                    expected_image_size=image.size,
                )
                _history, image, _elapsed = self._wait_after_history_action(history)
                next_page = self.history_reader.analyze(
                    image,
                    inherited_date_label=active_date_label,
                )
                if next_page.structure_signature == previous_signature:
                    no_change_scrolls += 1
                else:
                    no_change_scrolls = 0
                if no_change_scrolls >= 2:
                    result.failures.append("历史时间线未到达明确的非今天日期边界")
                    break

            if result.failures:
                result.status = "needs_manual_recovery"
            elif not found_today and result.date_boundary_reached:
                result.status = "completed_no_update"
            elif found_today and result.date_boundary_reached:
                result.status = "completed"
            else:
                result.status = "needs_manual_recovery"
                result.failures.append("today 扫描没有形成可解释的日期停止边界")
        except Exception as error:
            result.status = "needs_manual_recovery"
            result.failures.append(str(error))
            self._record_exception(
                event="account_scan_failed",
                error=error,
                account_key=account_key,
                retryable=True,
                recovery_action="保存账号结果和断点，人工处理后只恢复失败账号",
            )
        finally:
            if history is not None and self._page_is_registered(
                history,
                owned_handles=owned_handles,
                owned_tokens=owned_tokens,
            ):
                try:
                    self._close_owned_safely(
                        history,
                        owned_handles=owned_handles,
                        owned_tokens=owned_tokens,
                        account_key=account_key,
                    )
                except Exception as error:
                    result.status = "needs_manual_recovery"
                    result.failures.append(str(error))
            self.windows.focus(main)
            self._save_result(result)

        self._record_event(
            event="account_scan_finished",
            message=f"账号状态：{result.status}",
            account_key=account_key,
            severity="info" if result.status in SUCCESS_ACCOUNT_STATUSES else "warning",
            details={
                "article_count": len(result.articles),
                "failure_count": len(result.failures),
            },
        )
        return result

    def _scroll_contacts_to_top(self, main) -> tuple[ContactsProbe, object]:
        """只在任务启动时回到列表顶部，并确认顶部画面已经稳定。"""

        for _attempt in range(2):
            self.windows.focus(main)
            image = self.windows.capture(main)
            try:
                # 中间滚动画面可能读不到总数；这里只用 0 作为“已展开”探针，
                # 真正总数必须在回到顶部后重新读取。
                self.contacts_reader.analyze(image, expected_account_count=0)
            except ScreenReadError:
                section = self.contacts_reader.read_section_header(image)
                self.windows.click_relative(
                    main,
                    x=section.center_x,
                    y=section.center_y,
                    expected_image_size=image.size,
                )
                time.sleep(0.8)

            # Some PC WeChat builds move only a few rows per wheel injection.
            # Reuse the header coordinate while the window geometry is stable,
            # and only perform the relatively expensive OCR top check at a
            # bounded interval.  A fixed 20-step cap can strand a resume near
            # the bottom of a long list before it reaches the A group.
            current_image = self.windows.capture(main)
            section = self.contacts_reader.read_section_header(current_image)
            for scroll_attempt in range(120):
                if (
                    scroll_attempt % 4 == 0
                    and self.contacts_reader.is_at_contacts_top(current_image)
                ):
                    break
                self.windows.scroll_relative(
                    main,
                    x=section.left + 80,
                    y=current_image.height * 3 // 4,
                    wheel_dist=12,
                    expected_image_size=current_image.size,
                )
                time.sleep(0.25)
                current_image = self.windows.capture(main)
            else:
                continue

            try:
                first_image = self.windows.capture(main)
                first_probe = self.contacts_reader.analyze(first_image)
                time.sleep(0.5)
                second_image = self.windows.capture(main)
                second_probe = self.contacts_reader.analyze(second_image)
            except ScreenReadError:
                continue
            first_keys = tuple(row.visual_key for row in first_probe.visible_accounts)
            second_keys = tuple(row.visual_key for row in second_probe.visible_accounts)
            if (
                first_keys == second_keys
                and first_probe.expected_account_count == second_probe.expected_account_count
                and first_probe.owner_profile_hash == second_probe.owner_profile_hash
            ):
                return second_probe, second_image

        raise WeChatWindowError("公众号列表向上滚动后没有稳定到顶部")

    def _load_account_results(self, run_id: str) -> dict[str, AccountDiscoveryResult]:
        run_dir = self.data_dir / "runs" / run_id
        loaded: dict[str, AccountDiscoveryResult] = {}
        for path in run_dir.glob("account-*.json"):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                if payload.get("state_version") != STATE_VERSION:
                    continue
                payload["articles"] = [
                    DiscoveredArticle(**article) for article in payload.get("articles", [])
                ]
                payload["observations"] = [
                    CardObservation(**item) for item in payload.get("observations", [])
                ]
                result = AccountDiscoveryResult(**payload)
            except (OSError, TypeError, json.JSONDecodeError):
                continue
            loaded[result.wechat_id.casefold()] = result
        return loaded

    def _write_run_summary(
        self,
        *,
        state: ScanState,
        identified_ids: set[str],
        results: list[AccountDiscoveryResult],
        no_new_scrolls: int,
        reached_list_end: bool,
    ) -> Path:
        run_dir = self.data_dir / "runs" / state.run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        failed_accounts = _merged_failed_accounts(
            results=results,
            state_failures=state.failed_accounts,
        )
        failed_by_account_key = {
            str(item.get("account_key", "")): item for item in failed_accounts
        }
        unresolved_visual_rows = []
        mapped_row_signatures = set(state.row_signature_to_account_key)
        for row_signature in state.observed_row_signatures:
            if row_signature in mapped_row_signatures:
                continue
            failure = failed_by_account_key.get(f"visual:{row_signature}", {})
            unresolved_visual_rows.append(
                {
                    "row_signature": row_signature,
                    "display_name": str(failure.get("display_name", "")),
                    "reason": "profile_read_failed"
                    if failure
                    else "observed_row_without_identity",
                }
            )
        result_keys = {result.wechat_id.casefold() for result in results}
        observed_account_count = _count_observed_accounts(state)
        today_articles = [
            asdict(article)
            for result in results
            for article in result.articles
            if article.is_today and article.status != "duplicate"
        ]
        range_started = state.scan_scope != SCAN_SCOPE_RANGE or bool(state.start_account_key)
        if state.scan_scope in {SCAN_SCOPE_UNTIL_ACCOUNT, SCAN_SCOPE_RANGE}:
            range_started = (
                state.scan_scope != SCAN_SCOPE_RANGE or bool(state.start_account_key)
            )
            boundary_finished = bool(
                state.stop_after_completed
                and state.stop_after_account_key
                and state.stop_after_account_key in result_keys
            )
            complete = boundary_finished and not failed_accounts
            if complete:
                summary_status = (
                    "range_completed"
                    if state.scan_scope == SCAN_SCOPE_RANGE
                    else "bounded_test_completed"
                )
            elif boundary_finished:
                summary_status = (
                    "range_completed_with_failures"
                    if state.scan_scope == SCAN_SCOPE_RANGE
                    else "bounded_test_completed_with_failures"
                )
            else:
                summary_status = "incomplete"
        else:
            complete = (
                reached_list_end
                and observed_account_count == state.expected_account_count
                and len(identified_ids) == state.expected_account_count
                and len(result_keys) == state.expected_account_count
                and not failed_accounts
            )
            summary_status = "completed" if complete else "incomplete"
        payload = {
            "scan_run_id": state.run_id,
            "state_version": state.state_version,
            "scan_policy_version": state.scan_policy_version,
            "scan_mode": state.scan_mode,
            "scan_scope": state.scan_scope,
            "business_date": state.business_date,
            "owner_identity_status": state.owner_identity_status,
            "status": summary_status,
            # 已抓到的文章与“全列表是否无缺口”是两个独立结论。即使存在失败，
            # 本地 URL/CSV 也必须可供人工先行筛选；但 Hermes 仍由既有规则决定
            # 是否允许交接不完整批次。
            "results_status": "ready",
            "coverage_status": (
                "complete"
                if (
                    reached_list_end
                    and observed_account_count == state.expected_account_count
                    and len(identified_ids) == state.expected_account_count
                    and len(result_keys) == state.expected_account_count
                    and not failed_accounts
                )
                else "incomplete"
            ),
            "coverage_gap_count": max(
                0, state.expected_account_count - len(identified_ids)
            ),
            "coverage_gap_details": {
                "identified_count_gap": max(
                    0, state.expected_account_count - len(identified_ids)
                ),
                "failed_accounts": failed_accounts,
                "unresolved_visual_rows": unresolved_visual_rows,
                "evidence_file": "coverage-gap-evidence.json",
            },
            "started_at": state.started_at,
            "finished_at": _now_text(),
            "expected_account_count": state.expected_account_count,
            "observed_account_row_count": observed_account_count,
            # 视觉签名数量是滚动恢复诊断值，可能因同一长名称账号的选中态而
            # 大于真实账号数，因此单独记录，不能用于账号覆盖率验收。
            "observed_row_signature_count": len(state.observed_row_signatures),
            "identified_account_count": len(identified_ids),
            "account_result_count": len(result_keys),
            "consecutive_no_new_scrolls": no_new_scrolls,
            "reached_list_end": reached_list_end,
            "stop_boundary": {
                "requested_display_name": state.stop_after_display_name,
                "observed_display_name": state.stop_after_observed_display_name,
                "wechat_id": state.stop_after_account_key,
                "completed": state.stop_after_completed,
            },
            "start_boundary": {
                "requested_display_name": state.start_display_name,
                "observed_display_name": state.start_observed_display_name,
                "wechat_id": state.start_account_key,
                "reached": range_started,
            },
            "completed_accounts": sum(
                result.status in SUCCESS_ACCOUNT_STATUSES for result in results
            ),
            "failed_accounts": failed_accounts,
            "today_articles": today_articles,
        }
        path = run_dir / "summary.json"
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        _write_coverage_gap_evidence(
            run_dir,
            state=state,
            failed_accounts=failed_accounts,
            unresolved_visual_rows=unresolved_visual_rows,
        )
        _write_user_friendly_outputs(run_dir, today_articles)
        return path

    def _select_and_read_profile(
        self,
        *,
        main,
        image,
        row: VisibleAccountRow,
        expected_account_count: int | None = None,
    ) -> SelectedAccountProfile:
        last_profile: SelectedAccountProfile | None = None
        last_error: Exception | None = None
        current_image = image
        current_row = row

        # A failed click may be caused by the contact list redrawing after a
        # scroll.  Never reuse the old coordinate: retry once only if a fresh
        # screenshot still identifies exactly one matching row.
        for click_attempt in range(2):
            self.windows.click_relative(
                main,
                x=current_row.center_x,
                y=current_row.center_y,
                expected_image_size=current_image.size,
            )
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                time.sleep(0.4)
                try:
                    last_profile = self.contacts_reader.read_selected_profile(
                        self.windows.capture(main)
                    )
                    if (
                        _account_row_matches_profile(
                            current_row.display_name,
                            last_profile.display_name,
                        )
                        or _title_similarity(
                            current_row.display_name, last_profile.display_name
                        ) >= 0.82
                    ):
                        self.windows.park_pointer(main)
                        return last_profile
                except Exception as error:
                    last_error = error

            if click_attempt:
                break
            try:
                current_image = self.windows.capture(main)
                fresh_probe = self.contacts_reader.analyze(
                    current_image,
                    expected_account_count=expected_account_count,
                )
                candidates = [
                    candidate
                    for candidate in fresh_probe.visible_accounts
                    if _account_row_matches_profile(
                        row.display_name, candidate.display_name
                    )
                ]
                if len(candidates) != 1:
                    break
                current_row = candidates[0]
            except Exception as error:
                last_error = error
                break

        if last_profile is not None:
            # 初次列表 OCR 可能把一个字读错。点击后的资料页已经给出真实显示
            # 名称时，用同一纵向行在最新截图中的选中态再确认一次；这不是按名称
            # 猜账号，而是验证本次点击对应的当前可见行，随后仍以微信号入库。
            try:
                refreshed_image = self.windows.capture(main)
                refreshed_probe = self.contacts_reader.analyze(
                    refreshed_image,
                    expected_account_count=expected_account_count,
                )
                confirmed_rows = [
                    candidate
                    for candidate in refreshed_probe.visible_accounts
                    if abs(candidate.center_y - current_row.center_y) <= 12
                    and (
                        _account_row_matches_profile(
                            candidate.display_name, last_profile.display_name
                        )
                        or _title_similarity(
                            candidate.display_name, last_profile.display_name
                        ) >= 0.75
                    )
                ]
                if len(confirmed_rows) == 1:
                    self.windows.park_pointer(main)
                    return last_profile
            except Exception as error:
                last_error = error
            raise WeChatWindowError(
                "账号资料未切换到所点行："
                f"列表={row.display_name}；资料={last_profile.display_name}"
            )
        raise WeChatWindowError("点击账号后 4 秒内没有读到资料页") from last_error

    def enumerate_accounts(self, *, max_accounts: int | None = None) -> dict:
        """只向前枚举账号资料，不进入历史消息。"""

        main = self.windows.find_main()
        probe, _image = self._scroll_contacts_to_top(main)
        if max_accounts is not None and probe.expected_account_count > max_accounts:
            raise WeChatWindowError(
                f"当前账号数 {probe.expected_account_count} 超过上限 {max_accounts}"
            )

        cursor = ForwardAccountCursor()
        accounts: dict[str, dict[str, str]] = {}
        failures: list[dict[str, str]] = []
        no_new_scrolls = 0
        cursor_context: dict[str, object] = {}

        def save_result(*, run_error: Exception | None = None) -> dict:
            completed = (
                run_error is None
                and len(accounts) == probe.expected_account_count
                and no_new_scrolls >= 2
                and not failures
            )
            result = {
                "expected_account_count": probe.expected_account_count,
                "identified_account_count": len(accounts),
                "consecutive_no_new_scrolls": no_new_scrolls,
                "status": "completed" if completed else "incomplete",
                "accounts": list(accounts.values()),
                "failures": failures,
                "run_error": (
                    {
                        "error_type": type(run_error).__name__,
                        "message": str(run_error),
                        "recovery_action": "修正原因后从列表顶部重新执行只枚举",
                    }
                    if run_error is not None
                    else None
                ),
                "cursor_context": cursor_context,
            }
            path = self.data_dir / "enumeration-latest.json"
            path.write_text(
                json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            return result

        try:
            while True:
                image = self.windows.capture(main)
                current = self.contacts_reader.analyze(
                    image,
                    expected_account_count=probe.expected_account_count,
                )
                cursor_context = {
                    "phase": "observe",
                    "last_visible_anchors": list(cursor.last_visible_anchors),
                    "visible_rows": [
                        {"display_name": row.display_name, "visual_key": row.visual_key}
                        for row in current.visible_accounts
                    ],
                }
                observation = cursor.observe(current.visible_accounts)
                if observation.new_rows:
                    row = observation.new_rows[0]
                    try:
                        profile = self._select_and_read_profile(
                            main=main,
                            image=image,
                            row=row,
                            expected_account_count=probe.expected_account_count,
                        )
                        accounts[profile.wechat_id.casefold()] = {
                            "wechat_id": profile.wechat_id,
                            "display_name": profile.display_name,
                        }
                    except Exception as error:
                        failures.append(
                            {"display_name": row.display_name, "error": str(error)}
                        )
                    cursor.mark_processed(row.visual_key)
                    no_new_scrolls = 0
                    continue

                anchors = cursor.prepare_scroll(current.visible_accounts)
                self.windows.scroll_relative(
                    main,
                    x=current.section_title.left + 80,
                    y=image.height * 3 // 4,
                    wheel_dist=-2,
                    expected_image_size=image.size,
                )
                time.sleep(0.7)
                next_image = self.windows.capture(main)
                next_probe = self.contacts_reader.analyze(
                    next_image,
                    expected_account_count=probe.expected_account_count,
                )
                cursor_context = {
                    "phase": "after_scroll",
                    "last_visible_anchors": list(cursor.last_visible_anchors),
                    "visible_rows": [
                        {"display_name": row.display_name, "visual_key": row.visual_key}
                        for row in next_probe.visible_accounts
                    ],
                }
                try:
                    next_observation = cursor.observe(next_probe.visible_accounts)
                except ForwardCursorError as error:
                    self._record_exception(
                        event="list_cursor_lost",
                        error=error,
                        retryable=True,
                        recovery_action="保存最后两个账号锚点，修正后恢复同一任务",
                    )
                    raise ScanStateError(f"list_cursor_lost：{error}") from error
                self._record_event(
                    event="list_scroll_observed",
                    message="通讯录小步滚动后已重新识别视口",
                    details={
                        "before": [
                            {
                                "display_name": row.display_name,
                                "center_y": row.center_y,
                                "visual_key": row.visual_key,
                            }
                            for row in current.visible_accounts
                        ],
                        "after": [
                            {
                                "display_name": row.display_name,
                                "center_y": row.center_y,
                                "visual_key": row.visual_key,
                            }
                            for row in next_probe.visible_accounts
                        ],
                        "found_unprocessed_rows": bool(next_observation.new_rows),
                    },
                )
                # 恢复任务会从顶部经过多屏已完成账号。只要视口仍向下
                # 变化，就说明尚未到列表底部，不能把“没有新账号”当成
                # “滚轮没有移动”。
                no_new_scrolls = _updated_no_new_scrolls(
                    current_probe=current,
                    next_probe=next_probe,
                    found_new_rows=bool(next_observation.new_rows),
                    previous_count=no_new_scrolls,
                )
                if no_new_scrolls >= 2:
                    break
                # 下一轮会重新截图；锚点只用于验证滚动后的新画面。
                if next_observation.new_rows:
                    continue
                cursor.last_visible_anchors = anchors
        except Exception as error:
            save_result(run_error=error)
            raise WeChatWindowError(f"账号枚举停止：{error}") from error

        return save_result()

    def scan_all_accounts(
        self,
        *,
        requested_run_id: str,
        resume: bool = False,
        max_accounts: int | None = None,
        start_display_name: str = "",
        stop_after_display_name: str = "",
        max_processed_accounts: int | None = None,
        retry_failed_once: bool = False,
    ) -> dict:
        """从顶部只向前扫描，并在每个账号后保存断点。

        提供起止名称时，范围外账号只用于定位；两端账号均纳入扫描，完成
        结尾后立即停止。名称只用于首次定位，资料页微信号会写入断点。
        """

        start_display_name = start_display_name.strip()
        stop_after_display_name = stop_after_display_name.strip()
        scan_scope = (
            SCAN_SCOPE_RANGE
            if start_display_name and stop_after_display_name
            else SCAN_SCOPE_UNTIL_ACCOUNT
            if stop_after_display_name
            else SCAN_SCOPE_FULL
        )
        if start_display_name and not stop_after_display_name:
            raise ScanStateError("范围扫描必须同时填写开头和结尾账号")
        if scan_scope == SCAN_SCOPE_UNTIL_ACCOUNT:
            if max_processed_accounts is None or max_processed_accounts <= 0:
                raise ScanStateError("有界测试必须设置大于 0 的账号保险上限")
        elif max_processed_accounts is not None:
            raise ScanStateError("全量任务不能设置有界测试账号保险上限")

        main = self.windows.find_main()
        probe, _image = self._scroll_contacts_to_top(main)
        if max_accounts is not None and probe.expected_account_count > max_accounts:
            raise WeChatWindowError(
                f"当前账号数 {probe.expected_account_count} 超过上限 {max_accounts}，"
                "请检查本次命令和已登录微信账号"
            )

        business_date = _business_date_text()
        state_store = ScanStateStore(self.data_dir / "scan-state.json")
        if resume:
            state = state_store.load(
                owner_profile_hash=probe.owner_profile_hash,
                business_date=business_date,
                scan_scope=scan_scope,
                start_display_name=start_display_name,
                stop_after_display_name=stop_after_display_name,
                # 这里只延后头像比较；下面仍必须通过总数和顶部账号顺序，
                # 不能把这个开关当成无条件绕过账号隔离。
                allow_owner_hash_mismatch=True,
            )
            if state.expected_account_count != probe.expected_account_count:
                raise ScanStateError("恢复时通讯录账号总数发生变化")
            owner_hash_refreshed = False
            if state.owner_profile_hash != probe.owner_profile_hash:
                if not _top_rows_match_checkpoint(state, probe):
                    raise ScanStateError("当前微信账号与扫描断点不匹配")
                state.owner_profile_hash = probe.owner_profile_hash
                state.owner_identity_status = "weak_ui_reconfirmed"
                state_store.save(state)
                owner_hash_refreshed = True
            run_id = state.run_id
            self._emit(f"恢复扫描任务：{run_id}")
        else:
            owner_hash_refreshed = False
            run_id = requested_run_id
            state = state_store.create(
                run_id=run_id,
                owner_profile_hash=probe.owner_profile_hash,
                owner_identity_status="unverified",
                expected_account_count=probe.expected_account_count,
                business_date=business_date,
                scan_scope=scan_scope,
                start_display_name=start_display_name,
                stop_after_display_name=stop_after_display_name,
                initial_visible_row_signatures=[
                    row.visual_key for row in probe.visible_accounts[:5]
                ],
            )
            self._emit(
                f"新建扫描任务：{run_id}，预期账号 {probe.expected_account_count} 个"
            )

        self._set_run_log(run_id)
        if owner_hash_refreshed:
            self._record_event(
                event="owner_weak_fingerprint_refreshed",
                message="头像弱指纹变化，但列表总数和顶部账号顺序一致，已刷新本次弱指纹",
                severity="warning",
                details={"owner_identity_status": state.owner_identity_status},
            )
        self._record_event(
            event="scan_started" if not resume else "scan_resumed",
            message=(
                f"范围 today 扫描开始，从 {start_display_name} 到 {stop_after_display_name}"
                if scan_scope == SCAN_SCOPE_RANGE
                else f"有界 today 扫描开始，完成 {stop_after_display_name} 后停止"
                if scan_scope == SCAN_SCOPE_UNTIL_ACCOUNT
                else "全量 today 扫描开始"
            ),
            details={
                "expected_account_count": state.expected_account_count,
                "business_date": state.business_date,
                "owner_identity_status": state.owner_identity_status,
                "scan_scope": state.scan_scope,
                "start_display_name": state.start_display_name,
                "stop_after_display_name": state.stop_after_display_name,
                "max_processed_accounts": max_processed_accounts,
            },
        )

        completed_ids = set(state.completed_account_keys)
        identified_ids = set(state.row_signature_to_account_key.values())
        results_by_id = self._load_account_results(run_id) if resume else {}
        cursor = ForwardAccountCursor(
            processed_keys=_processed_row_signatures_for_resume(state),
            key_aliases=state.row_signature_to_account_key,
        )
        no_new_scrolls = 0
        reached_list_end = False
        viewport_sequence = 0
        # 恢复任务每次都从顶部重新定位；已找到开头不等于本轮已经越过开头。
        range_active_in_current_pass = (
            state.scan_scope != SCAN_SCOPE_RANGE or bool(state.start_account_key)
        )

        if (
            state.scan_scope in {SCAN_SCOPE_UNTIL_ACCOUNT, SCAN_SCOPE_RANGE}
            and state.stop_after_completed
            and not state.failed_accounts
        ):
            summary_path = self._write_run_summary(
                state=state,
                identified_ids=identified_ids,
                results=list(results_by_id.values()),
                no_new_scrolls=0,
                reached_list_end=False,
            )
            return json.loads(summary_path.read_text(encoding="utf-8"))

        try:
            while True:
                self.windows.focus(main)
                image = self.windows.capture(main)
                current_probe = self.contacts_reader.analyze(
                    image,
                    expected_account_count=state.expected_account_count,
                )
                if current_probe.owner_profile_hash != state.owner_profile_hash:
                    if (
                        current_probe.expected_account_count
                        == state.expected_account_count
                        and _weak_owner_context_matches(
                            state=state,
                            cursor=cursor,
                            probe=current_probe,
                        )
                    ):
                        state.owner_profile_hash = current_probe.owner_profile_hash
                        state.owner_identity_status = "weak_ui_reconfirmed"
                        state_store.save(state)
                        self._record_event(
                            event="owner_weak_fingerprint_refreshed",
                            message="头像弱指纹变化，但已确认账号行锚点仍在当前视口，继续扫描",
                            severity="warning",
                            details={
                                "owner_identity_status": state.owner_identity_status,
                                "known_visible_account_count": sum(
                                    cursor.key_aliases.get(
                                        row.visual_key, row.visual_key
                                    )
                                    in set(state.row_signature_to_account_key.values())
                                    for row in current_probe.visible_accounts
                                ),
                            },
                        )
                    else:
                        raise ScanStateError(
                            "扫描过程中检测到微信账号界面指纹发生切换，且当前视口没有足够的已确认账号锚点"
                        )
                if current_probe.expected_account_count != state.expected_account_count:
                    raise ScanStateError("account_list_changed：扫描过程中账号总数发生变化")

                viewport_sequence += 1
                state_store.record_visible_rows(
                    state,
                    rows=[
                        {
                            "display_name": row.display_name,
                            "center_y": row.center_y,
                            "visual_key": row.visual_key,
                        }
                        for row in current_probe.visible_accounts
                    ],
                    viewport_sequence=viewport_sequence,
                )

                try:
                    observation = cursor.observe(current_probe.visible_accounts)
                except ForwardCursorError as error:
                    self._record_exception(
                        event="list_cursor_lost",
                        error=error,
                        retryable=False,
                        recovery_action="停止当前全量任务，保留最后两个账号锚点供人工恢复",
                    )
                    raise ScanStateError(f"list_cursor_lost：{error}") from error

                if observation.new_rows:
                    no_new_scrolls = 0
                    if (
                        max_processed_accounts is not None
                        and len(results_by_id) >= max_processed_accounts
                    ):
                        raise ScanStateError(
                            "bounded_account_limit_reached：达到有界测试账号保险上限，"
                            "仍未完成终点账号"
                        )
                    row = observation.new_rows[0]
                    account_key = state.row_signature_to_account_key.get(row.visual_key, "")
                    profile: SelectedAccountProfile | None = None
                    try:
                        if not account_key:
                            profile = self._select_and_read_profile(
                                main=main,
                                image=image,
                                row=row,
                                expected_account_count=state.expected_account_count,
                            )
                            account_key = profile.wechat_id.casefold()
                            state_store.record_row_identity(
                                state,
                                row_signature=row.visual_key,
                                account_key=account_key,
                            )
                            cursor.register_alias(
                                visual_key=row.visual_key,
                                account_key=account_key,
                            )
                            state_store.resolve_visual_failure(
                                state,
                                row_signature=row.visual_key,
                            )
                        else:
                            identified_ids.add(account_key)
                    except Exception as error:
                        temporary_key = f"visual:{row.visual_key}"
                        range_navigation_failure = (
                            state.scan_scope == SCAN_SCOPE_RANGE
                            and not range_active_in_current_pass
                        )
                        if not range_navigation_failure:
                            state_store.record_observed_row(
                                state,
                                row_signature=row.visual_key,
                            )
                            state_store.record_failure(
                                state,
                                account_key=temporary_key,
                                display_name=row.display_name,
                                error=str(error),
                                error_type=type(error).__name__,
                                visible_anchors=list(cursor.last_visible_anchors),
                            )
                        cursor.mark_processed(row.visual_key)
                        self._record_exception(
                            event="account_profile_read_failed",
                            error=error,
                            account_key=temporary_key,
                            retryable=True,
                            recovery_action="本轮不重复点击该行，任务结束后人工恢复",
                        )
                        continue

                    cursor.mark_processed(row.visual_key)
                    if profile is None:
                        # 已有签名映射只在恢复任务中出现；已完成账号无需再次点击。
                        if account_key in completed_ids:
                            self._emit(f"断点已完成，按行签名跳过：{row.display_name}")
                            continue
                        # 未完成账号仍需打开资料页，读取最新按钮坐标和显示名称。
                        profile = self._select_and_read_profile(
                            main=main,
                            image=image,
                            row=row,
                            expected_account_count=state.expected_account_count,
                        )

                    identified_ids.add(account_key)
                    if state.scan_scope == SCAN_SCOPE_RANGE:
                        is_start_target = (
                            account_key == state.start_account_key
                            if state.start_account_key
                            else _is_bounded_stop_target(
                                profile.display_name,
                                state.start_display_name,
                            )
                        )
                        if not range_active_in_current_pass:
                            if not is_start_target:
                                self._emit(f"范围开头前，仅定位跳过：{profile.display_name}")
                                continue
                            range_active_in_current_pass = True
                            state.start_account_key = account_key
                            state.start_observed_display_name = profile.display_name
                            state_store.save(state)
                            self._record_event(
                                event="range_start_reached",
                                message=f"已到达范围开头：{profile.display_name}",
                                account_key=account_key,
                            )
                    is_stop_target = bool(
                        state.scan_scope in {SCAN_SCOPE_UNTIL_ACCOUNT, SCAN_SCOPE_RANGE}
                        and range_active_in_current_pass
                        and _is_bounded_stop_target(
                            profile.display_name,
                            state.stop_after_display_name,
                        )
                    )
                    if is_stop_target:
                        # 先保存资料页读取到的真实身份。即使终点账号随后失败，
                        # 恢复任务也不会再依赖可能变化的显示名称。
                        state.stop_after_account_key = account_key
                        state.stop_after_observed_display_name = profile.display_name
                        state_store.save(state)
                    if account_key in completed_ids:
                        self._emit(f"断点已完成，跳过：{profile.display_name}")
                        if is_stop_target:
                            state.stop_after_completed = True
                            state_store.save(state)
                            break
                        continue

                    previous_result = _terminal_account_result(
                        results_by_id,
                        account_key,
                    )
                    if previous_result is not None:
                        self._emit(
                            f"本任务已有终态结果，跳过重复行：{profile.display_name}"
                        )
                        self._record_event(
                            event="duplicate_account_row_skipped",
                            message="同一微信号的其他视觉行已产生终态结果",
                            account_key=account_key,
                            severity=(
                                "info"
                                if previous_result.status in SUCCESS_ACCOUNT_STATUSES
                                else "warning"
                            ),
                            details={"existing_status": previous_result.status},
                        )
                        if is_stop_target:
                            state.stop_after_completed = (
                                previous_result.status in SUCCESS_ACCOUNT_STATUSES
                            )
                            state_store.save(state)
                            break
                        continue

                    state_store.begin_account(state, account_key=account_key)
                    result = self.scan_selected_account(
                        run_id=run_id,
                        business_date=state.business_date,
                        prior_url_hashes=set(state.observed_url_hashes),
                    )
                    results_by_id[account_key] = result
                    if result.status in SUCCESS_ACCOUNT_STATUSES:
                        completed_ids.add(account_key)
                        state_store.complete_account(
                            state,
                            account_key=account_key,
                            visible_anchors=list(cursor.last_visible_anchors),
                            url_hashes=[article.url_hash for article in result.articles],
                        )
                    else:
                        state_store.record_failure(
                            state,
                            account_key=account_key,
                            display_name=result.display_name,
                            error="；".join(result.failures) or result.status,
                            error_type="AccountDiscoveryIncomplete",
                            retry_count=result.retry_count,
                            visible_anchors=list(cursor.last_visible_anchors),
                        )
                    if is_stop_target:
                        state.stop_after_completed = (
                            result.status in SUCCESS_ACCOUNT_STATUSES
                        )
                        state_store.save(state)
                        self._record_event(
                            event="bounded_stop_reached",
                            message=(
                                f"终点账号 {profile.display_name} 已完成，停止向后扫描"
                                if state.stop_after_completed
                                else f"终点账号 {profile.display_name} 扫描失败，停止向后扫描"
                            ),
                            account_key=account_key,
                            severity=(
                                "info" if state.stop_after_completed else "warning"
                            ),
                        )
                        break
                    continue

                try:
                    anchors = cursor.prepare_scroll(current_probe.visible_accounts)
                except ForwardCursorError as error:
                    raise ScanStateError(str(error)) from error
                state_store.record_list_cursor(state, visible_anchors=list(anchors))
                self.windows.scroll_relative(
                    main,
                    x=current_probe.section_title.left + 80,
                    y=image.height * 3 // 4,
                    wheel_dist=-2,
                    expected_image_size=image.size,
                )
                time.sleep(0.7)
                next_image = self.windows.capture(main)
                next_probe = self.contacts_reader.analyze(
                    next_image,
                    expected_account_count=state.expected_account_count,
                )
                viewport_sequence += 1
                state_store.record_visible_rows(
                    state,
                    rows=[
                        {
                            "display_name": row.display_name,
                            "center_y": row.center_y,
                            "visual_key": row.visual_key,
                        }
                        for row in next_probe.visible_accounts
                    ],
                    viewport_sequence=viewport_sequence,
                )
                try:
                    next_observation = cursor.observe(next_probe.visible_accounts)
                except ForwardCursorError as error:
                    self._record_exception(
                        event="list_cursor_lost",
                        error=error,
                        retryable=True,
                        recovery_action="保存最后两个账号锚点，修正后恢复同一任务",
                    )
                    raise ScanStateError(f"list_cursor_lost：{error}") from error
                self._record_event(
                    event="list_scroll_observed",
                    message="通讯录小步滚动后已重新识别视口",
                    details={
                        "before": [
                            {
                                "display_name": row.display_name,
                                "center_y": row.center_y,
                                "visual_key": row.visual_key,
                            }
                            for row in current_probe.visible_accounts
                        ],
                        "after": [
                            {
                                "display_name": row.display_name,
                                "center_y": row.center_y,
                                "visual_key": row.visual_key,
                            }
                            for row in next_probe.visible_accounts
                        ],
                        "found_unprocessed_rows": bool(next_observation.new_rows),
                    },
                )
                no_new_scrolls = _updated_no_new_scrolls(
                    current_probe=current_probe,
                    next_probe=next_probe,
                    found_new_rows=bool(next_observation.new_rows),
                    previous_count=no_new_scrolls,
                )
                if no_new_scrolls >= 2:
                    reached_list_end = True
                    break
        except Exception as error:
            state.status = "incomplete"
            state_store.save(state)
            self._record_exception(
                event="scan_stopped",
                error=error,
                retryable=True,
                recovery_action="保存断点并停止输入，处理原因后使用同一任务恢复",
            )
            raise

        if state.scan_scope in {SCAN_SCOPE_UNTIL_ACCOUNT, SCAN_SCOPE_RANGE}:
            if state.stop_after_completed and not state.failed_accounts:
                state.status = (
                    "range_completed"
                    if state.scan_scope == SCAN_SCOPE_RANGE
                    else "bounded_test_completed"
                )
            elif state.stop_after_completed:
                state.status = (
                    "range_completed_with_failures"
                    if state.scan_scope == SCAN_SCOPE_RANGE
                    else "bounded_test_completed_with_failures"
                )
            else:
                state.status = "incomplete"
        else:
            state.status = (
                "completed"
                if reached_list_end
                and len(identified_ids) == state.expected_account_count
                and len(results_by_id) == state.expected_account_count
                and not state.failed_accounts
                else "incomplete"
            )
        state_store.save(state)
        summary_path = self._write_run_summary(
            state=state,
            identified_ids=identified_ids,
            results=list(results_by_id.values()),
            no_new_scrolls=no_new_scrolls,
            reached_list_end=reached_list_end,
        )
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        self._record_event(
            event="scan_finished",
            message=f"扫描任务状态：{summary['status']}",
            severity=(
                "info"
                if summary["status"]
                in {"completed", "bounded_test_completed", "range_completed"}
                else "warning"
            ),
            details={
                "observed_account_row_count": summary["observed_account_row_count"],
                "identified_account_count": summary["identified_account_count"],
                "account_result_count": summary["account_result_count"],
                "failed_account_count": len(summary["failed_accounts"]),
            },
        )
        # 首轮结果已经落盘。随后仅重新遍历通讯录定位失败账号；已完成账号不会
        # 再打开历史消息。第二次也失败时立即结束，避免无限重跑。
        if retry_failed_once and summary["failed_accounts"]:
            self._record_event(
                event="targeted_retry_started",
                message="首轮结果已输出，开始一次仅针对失败账号的补抓遍历",
                severity="warning",
                details={
                    "failed_account_count": len(summary["failed_accounts"]),
                    "results_status": summary["results_status"],
                },
            )
            return self.scan_all_accounts(
                requested_run_id=run_id,
                resume=True,
                max_accounts=max_accounts,
                start_display_name=start_display_name,
                stop_after_display_name=stop_after_display_name,
                max_processed_accounts=max_processed_accounts,
                retry_failed_once=False,
            )
        return summary
