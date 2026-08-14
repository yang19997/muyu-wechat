"""给非程序员使用的 Discovery 本地命令入口。"""

import argparse
from dataclasses import asdict
from datetime import datetime
import json
from pathlib import Path
import sys

from rapidocr_onnxruntime import RapidOCR

from .article_identity import ArticleIdentityError, build_article_identity
from .discovery_runner import DiscoveryRunner, SUCCESS_ACCOUNT_STATUSES
from .history_reader import HistoryScreenReader
from .live_page_session import LivePageSessionError, LivePageSessionRunner
from .hermes_handoff import (
    DEFAULT_CONFIG_PATH,
    HermesHandoffError,
    submit_run,
)
from .scan_state import ScanStateError
from .screen_reader import ContactsScreenReader, ScreenReadError
from .windows_adapter import WeChatWindowError, WeChatWindows


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "data"
MAX_BOUNDED_TOTAL_ACCOUNTS = 1000
MAX_BOUNDED_PROCESSED_ACCOUNTS = 80


def _safe_progress(message: str) -> None:
    """终端输出异常时不能中断正在运行的微信扫描。"""

    try:
        print(message, flush=True)
    except (OSError, ValueError, UnicodeError):
        # Windows 控制台或管道关闭时，进度显示可以丢失；扫描结果仍由本地
        # 事件日志和断点文件保存，不能把输出故障写成账号失败。
        return


def _write_local_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def run_probe(args: argparse.Namespace) -> int:
    windows = WeChatWindows()
    main = windows.find_main()
    windows.focus(main)
    image = windows.capture(main)

    reader = ContactsScreenReader(RapidOCR())
    probe = reader.analyze(image)
    payload = {
        "observed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "expected_account_count": probe.expected_account_count,
        "owner_profile_hash": probe.owner_profile_hash,
        "visible_accounts": [asdict(row) for row in probe.visible_accounts],
    }
    _write_local_json(DATA_DIR / "probe-latest.json", payload)
    if args.save_screenshot:
        image.save(DATA_DIR / "probe-latest.png")

    print(f"通讯录账号总数：{probe.expected_account_count}")
    print(f"当前画面识别账号行：{len(probe.visible_accounts)}")
    for index, row in enumerate(probe.visible_accounts, start=1):
        print(f"  {index}. {row.display_name}（置信度 {row.confidence:.2f}）")
    print("结果已保存到 data/probe-latest.json")
    return 0


def inspect_history(_args: argparse.Namespace) -> int:
    windows = WeChatWindows()
    reader = HistoryScreenReader(RapidOCR())
    main = windows.find_main()

    def local_history_contract(window) -> bool:
        page = reader.analyze(windows.capture(window))
        return bool(page.cards or page.visible_date_labels or page.tab_points)

    history = windows.find_active_history_page(
        main,
        local_contract_detector=local_history_contract,
    )
    history, _image, elapsed = windows.wait_for_stable_history(
        history=history,
        structure_reader=lambda image: reader.analyze(image).structure_signature,
    )
    print(f"历史消息页面：{history.window_text()}（{history.surface_kind}）")
    print(f"页面连续稳定，等待时间：{elapsed:.1f} 秒")
    return 0


def inspect_article(args: argparse.Namespace) -> int:
    windows = WeChatWindows()
    main = windows.find_main()
    article = windows.find_active_article_page(main)
    windows.focus(article)
    metadata = windows.read_article_metadata(article)
    print(f"标题：{metadata.title}")
    print(f"公众号：{metadata.account_name}")
    print(f"发布时间：{metadata.published_at}")

    if args.copy_url:
        raw_url = windows.copy_article_url(
            article,
            run_id=datetime.now().strftime("%Y%m%d-%H%M%S"),
        )
        identity = build_article_identity(raw_url)
        print(f"URL 校验：通过（{identity.strategy}）")
        print(f"文章指纹：{identity.fingerprint}")
        print("已取得清理后的 URL；真实链接不在终端输出。")
    return 0


def scan_selected(_args: argparse.Namespace) -> int:
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    result = DiscoveryRunner(
        data_dir=DATA_DIR,
        progress=_safe_progress,
    ).scan_selected_account(run_id=run_id)
    print(f"账号：{result.display_name}（{result.wechat_id}）")
    print(f"状态：{result.status}")
    print(f"历史页等待：{result.refresh_wait_seconds:.1f} 秒")
    print(f"已校验文章：{len(result.articles)}")
    print(f"其中今天文章：{sum(article.is_today for article in result.articles)}")
    print(f"日期停止边界：{result.stop_date_label or '未到达'}")
    if result.failures:
        print("异常：")
        for failure in result.failures:
            print(f"  - {failure}")
    print(f"结果保存在 data/runs/{run_id}/")
    return 0 if result.status in SUCCESS_ACCOUNT_STATUSES else 2


def _live_page_runner() -> LivePageSessionRunner:
    return LivePageSessionRunner(
        data_dir=DATA_DIR,
        windows=WeChatWindows(),
        history_reader=HistoryScreenReader(RapidOCR()),
    )


def inspect_current_page(args: argparse.Namespace) -> int:
    try:
        snapshot = _live_page_runner().inspect_current_page(run_id=args.run_id)
    except LivePageSessionError as error:
        print(f"当前页面未执行动作：{error}", file=sys.stderr)
        return 2
    print(f"当前阶段：{snapshot.phase}")
    print(f"今天普通文章候选：{snapshot.today_article_count}")
    print(f"现场记录：data/runs/{args.run_id}/live-page-session.json")
    return 0


def open_current_today_article(args: argparse.Namespace) -> int:
    try:
        snapshot = _live_page_runner().open_current_today_article(run_id=args.run_id)
    except LivePageSessionError as error:
        print(f"当前页面未继续点击：{error}", file=sys.stderr)
        return 2
    print(f"当前阶段：{snapshot.phase}")
    print(f"现场记录：data/runs/{args.run_id}/live-page-session.json")
    return 0


def return_current_article_to_history(args: argparse.Namespace) -> int:
    try:
        snapshot = _live_page_runner().return_current_article_to_history(
            run_id=args.run_id
        )
    except LivePageSessionError as error:
        print(f"当前页面未执行返回：{error}", file=sys.stderr)
        return 2
    print(f"当前阶段：{snapshot.phase}")
    print(f"现场记录：data/runs/{args.run_id}/live-page-session.json")
    return 0


def scan_all(args: argparse.Namespace) -> int:
    """从通讯录顶部扫至底部；只在完整覆盖条件满足后写 completed。"""

    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    summary = DiscoveryRunner(
        data_dir=DATA_DIR,
        progress=_safe_progress,
    ).scan_all_accounts(
        requested_run_id=run_id,
        resume=args.resume,
        retry_failed_once=False,
    )
    print(f"任务状态：{summary['status']}")
    print(
        "账号覆盖："
        f"{summary['identified_account_count']}/{summary['expected_account_count']}"
    )
    print(f"今天文章：{len(summary['today_articles'])}")
    print(f"失败账号：{len(summary['failed_accounts'])}")
    run_dir = f"data/runs/{summary['scan_run_id']}"
    print(f"完整结果：{run_dir}/summary.json")
    print(f"纯 URL 列表：{run_dir}/today_urls.txt")
    print(f"Excel 文章表：{run_dir}/today_articles.csv")
    return 0 if summary.get("results_status") == "ready" else 2


def scan_range(args: argparse.Namespace) -> int:
    """只扫描用户明确指定的起止账号，范围外账号只作列表定位。"""

    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    summary = DiscoveryRunner(
        data_dir=DATA_DIR,
        progress=_safe_progress,
    ).scan_all_accounts(
        requested_run_id=run_id,
        resume=args.resume,
        start_display_name=args.start_display_name,
        stop_after_display_name=args.stop_after_display_name,
        retry_failed_once=args.retry_failed_once,
    )
    print(f"任务状态：{summary['status']}")
    print(
        "扫描范围："
        f"{summary['start_boundary']['observed_display_name'] or args.start_display_name}"
        f" 至 {summary['stop_boundary']['observed_display_name'] or args.stop_after_display_name}"
    )
    print(f"已生成账号结果：{summary['account_result_count']}")
    print(f"今天文章：{len(summary['today_articles'])}")
    print(f"失败账号：{len(summary['failed_accounts'])}")
    run_dir = f"data/runs/{summary['scan_run_id']}"
    print(f"完整结果：{run_dir}/summary.json")
    print(f"纯 URL 列表：{run_dir}/today_urls.txt")
    print(f"Excel 文章表：{run_dir}/today_articles.csv")
    if args.handoff:
        try:
            result = submit_run(
                DATA_DIR / "runs" / summary["scan_run_id"],
                config_path=Path(args.handoff_config),
                allow_incomplete=args.allow_incomplete_handoff,
            )
        except HermesHandoffError as error:
            # 扫描结果已经落盘；交接失败不能改写本次 Discovery 的业务状态。
            print(f"Hermes 交接未完成：{error}", file=sys.stderr)
            return 3
        if result.skipped_no_articles:
            print("Hermes 交接：今天没有最终文章，未触发云端任务")
        else:
            print(f"Hermes 交接：已提交 {result.article_count} 篇文章")
        print(f"交接回执：{result.receipt_path.relative_to(PROJECT_ROOT)}")
    # 范围命令还必须确认终点；“结果已落盘”不能伪装成范围完成。
    boundary = summary.get("stop_boundary", {})
    if not boundary.get("completed", False):
        print("范围终点未确认，任务标记为不完整。", file=sys.stderr)
        return 2
    # 失败账号不会阻断本地结果文件；命令成功表示本轮边界已安全落盘。
    return 0 if summary.get("results_status") == "ready" else 2


def handoff_run(args: argparse.Namespace) -> int:
    """只交接已有结果，不调用或重试微信 Discovery。"""

    result = submit_run(
        DATA_DIR / "runs" / args.run_id,
        config_path=Path(args.handoff_config),
        allow_incomplete=args.allow_incomplete,
    )
    if result.skipped_no_articles:
        print("Hermes 交接：今天没有最终文章，未触发云端任务")
    else:
        print(f"Hermes 交接：已提交 {result.article_count} 篇文章")
    print(f"交接回执：{result.receipt_path.relative_to(PROJECT_ROOT)}")
    print(f"过滤回执：{result.filter_report_path.relative_to(PROJECT_ROOT)}")
    return 0


def scan_until(args: argparse.Namespace) -> int:
    """运行一次有明确终点的压力测试，不能把结果称为全量完成。"""

    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    summary = DiscoveryRunner(
        data_dir=DATA_DIR,
        progress=_safe_progress,
    ).scan_all_accounts(
        requested_run_id=run_id,
        resume=args.resume,
        max_accounts=args.max_accounts,
        stop_after_display_name=args.stop_after_display_name,
        max_processed_accounts=args.max_processed_accounts,
        retry_failed_once=args.retry_failed_once,
    )
    print(f"任务状态：{summary['status']}")
    print(f"大号当前列表总数：{summary['expected_account_count']}")
    print(f"实际生成账号结果：{summary['account_result_count']}")
    boundary = summary["stop_boundary"]
    print(
        "终点账号："
        f"{boundary['observed_display_name'] or boundary['requested_display_name']}"
        f"（{'已完成' if boundary['completed'] else '未完成'}）"
    )
    print(f"今天文章：{len(summary['today_articles'])}")
    print(f"失败账号：{len(summary['failed_accounts'])}")
    run_dir = f"data/runs/{summary['scan_run_id']}"
    print(f"完整结果：{run_dir}/summary.json")
    print(f"纯 URL 列表：{run_dir}/today_urls.txt")
    print(f"Excel 文章表：{run_dir}/today_articles.csv")
    return 0 if summary["status"] == "bounded_test_completed" else 2


def enumerate_accounts(args: argparse.Namespace) -> int:
    result = DiscoveryRunner(
        data_dir=DATA_DIR,
        progress=_safe_progress,
    ).enumerate_accounts()
    print(f"枚举状态：{result['status']}")
    print(
        "账号覆盖："
        f"{result['identified_account_count']}/{result['expected_account_count']}"
    )
    if result["failures"]:
        print(f"识别失败：{len(result['failures'])}")
    print("结果保存在 data/enumeration-latest.json")
    return 0 if result["status"] == "completed" else 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="PC 微信公众号 Discovery MVP")
    subparsers = parser.add_subparsers(dest="command", required=True)

    probe_parser = subparsers.add_parser(
        "probe", help="只读取当前通讯录界面，不点击公众号"
    )
    probe_parser.add_argument(
        "--save-screenshot",
        action="store_true",
        help="把本机调试截图保存到 data/，默认不保存",
    )
    probe_parser.set_defaults(handler=run_probe)

    history_parser = subparsers.add_parser(
        "inspect-history", help="只验证已打开历史消息窗口是否稳定"
    )
    history_parser.set_defaults(handler=inspect_history)

    article_parser = subparsers.add_parser(
        "inspect-article", help="读取已打开文章顶部元数据"
    )
    article_parser.add_argument(
        "--copy-url",
        action="store_true",
        help="显式允许点击复制链接并生成稳定文章指纹",
    )
    article_parser.set_defaults(handler=inspect_article)

    selected_parser = subparsers.add_parser(
        "scan-selected",
        help="扫描当前资料页已选中的一个公众号，用于 MVP 验证",
    )
    selected_parser.set_defaults(handler=scan_selected)

    live_inspect_parser = subparsers.add_parser(
        "inspect-current-page",
        help="只读取当前已打开页面，不打开历史消息、不关闭页面",
    )
    live_inspect_parser.add_argument("--run-id", required=True)
    live_inspect_parser.set_defaults(handler=inspect_current_page)

    live_open_parser = subparsers.add_parser(
        "open-current-today-article",
        help="从当前已确认历史页只点击一次今天文章，不重新打开历史消息",
    )
    live_open_parser.add_argument("--run-id", required=True)
    live_open_parser.set_defaults(handler=open_current_today_article)

    live_return_parser = subparsers.add_parser(
        "return-current-article-to-history",
        help="从当前同窗文章页返回历史页，不关闭或重新打开页面",
    )
    live_return_parser.add_argument("--run-id", required=True)
    live_return_parser.set_defaults(handler=return_current_article_to_history)

    all_parser = subparsers.add_parser(
        "scan-all",
        help="从通讯录顶部扫描到列表底部，不自动补抓失败账号",
    )
    all_parser.add_argument(
        "--resume",
        action="store_true",
        help="恢复 data/scan-state.json 中未完成的任务",
    )
    all_parser.set_defaults(handler=scan_all)

    range_parser = subparsers.add_parser(
        "scan-range",
        help="只扫描指定开头账号到结尾账号之间的范围（两端都包含）",
    )
    range_parser.add_argument(
        "--start-display-name",
        required=True,
        help="开头账号资料页显示名称；该账号包含在扫描结果中",
    )
    range_parser.add_argument(
        "--stop-after-display-name",
        required=True,
        help="结尾账号资料页显示名称；该账号包含在扫描结果中",
    )
    range_parser.add_argument(
        "--resume",
        action="store_true",
        help="使用相同开头和结尾账号恢复 data/scan-state.json 中的任务",
    )
    range_parser.add_argument(
        "--handoff",
        action="store_true",
        help="扫描结果落盘后自动交给已配置的 Hermes；交接失败不会丢失本地结果",
    )
    range_parser.add_argument(
        "--allow-incomplete-handoff",
        action="store_true",
        help="明确允许把含失败账号的扫描结果交给 Hermes，日报可能遗漏",
    )
    range_parser.add_argument(
        "--retry-failed-once",
        action="store_true",
        help="首轮结束后额外补抓失败账号一次；默认不补抓",
    )
    range_parser.add_argument(
        "--handoff-config",
        default=str(DEFAULT_CONFIG_PATH),
        help=argparse.SUPPRESS,
    )
    range_parser.set_defaults(handler=scan_range)

    handoff_parser = subparsers.add_parser(
        "handoff",
        help="只把一个已完成的本地运行交给 Hermes，不重新扫描微信",
    )
    handoff_parser.add_argument("--run-id", required=True, help="data/runs 中的运行编号")
    handoff_parser.add_argument(
        "--allow-incomplete",
        action="store_true",
        help="明确允许提交含失败账号的结果，日报可能遗漏",
    )
    handoff_parser.add_argument(
        "--handoff-config", default=str(DEFAULT_CONFIG_PATH), help=argparse.SUPPRESS
    )
    handoff_parser.set_defaults(handler=handoff_run)

    until_parser = subparsers.add_parser(
        "scan-until",
        help="从顶部顺序扫描，完成指定账号后立即停止",
    )
    until_parser.add_argument(
        "--stop-after-display-name",
        required=True,
        help="终点资料页显示名称；终点账号包含在结果中",
    )
    until_parser.add_argument(
        "--resume",
        action="store_true",
        help="恢复 data/scan-state.json 中同一终点的未完成任务",
    )
    until_parser.add_argument(
        "--max-accounts",
        type=int,
        default=MAX_BOUNDED_TOTAL_ACCOUNTS,
        help="当前大号列表总数的安全上限，默认 1000",
    )
    until_parser.add_argument(
        "--max-processed-accounts",
        type=int,
        default=MAX_BOUNDED_PROCESSED_ACCOUNTS,
        help="终点未命中时最多处理的账号数，默认 80",
    )
    until_parser.add_argument(
        "--retry-failed-once",
        action="store_true",
        help="首轮结束后额外补抓失败账号一次；默认不补抓",
    )
    until_parser.set_defaults(handler=scan_until)

    enumerate_parser = subparsers.add_parser(
        "enumerate-accounts",
        help="只顺序枚举账号资料，不打开历史消息",
    )
    enumerate_parser.set_defaults(handler=enumerate_accounts)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except (
        ArticleIdentityError,
        ScanStateError,
        ScreenReadError,
        WeChatWindowError,
        HermesHandoffError,
    ) as error:
        print(f"未完成：{error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
