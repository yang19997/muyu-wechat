"""把已落盘的 Discovery 结果批量交给云端 Hermes。

本模块故意不参与微信界面操作。这样 Hermes、网络或飞书发生异常时，已经
得到的本地 URL 和扫描断点仍然可用，人工只需恢复交接，不必重扫微信。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
import hashlib
import hmac
import json
from pathlib import Path
import shutil
import socket
import subprocess
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen


class HermesHandoffError(RuntimeError):
    """交接无法安全完成时给出不含密钥和 URL 的业务提示。"""


@dataclass(frozen=True)
class HermesHandoffConfig:
    ssh_host: str
    ssh_port: int
    ssh_user: str
    ssh_identity_file: Path
    remote_webhook_port: int
    webhook_name: str
    remote_secret_path: str
    excluded_account_names: frozenset[str]
    connect_timeout_seconds: int
    request_timeout_seconds: int


@dataclass(frozen=True)
class HandoffResult:
    run_id: str
    article_count: int
    receipt_path: Path
    filter_report_path: Path
    response_status: int | None
    skipped_no_articles: bool = False


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "hermes_handoff.json"
RECEIPT_FILENAME = "hermes-handoff-receipt.json"
FILTER_REPORT_FILENAME = "hermes-handoff-filter-report.json"
EVENT_TYPE = "wechat.daily.urls"
HERMES_EXCLUSION_REASON = "excluded_from_hermes_daily_by_user_rule"
SUCCESS_SCAN_STATUSES = {
    "completed",
    "range_completed",
    "bounded_test_completed",
}


def load_config(path: Path) -> HermesHandoffConfig:
    """读取不含密钥的本地连接参数。"""

    if not path.is_file():
        raise HermesHandoffError(
            "未找到 Hermes 交接配置。首次配置前不会自动上传任何 URL。"
        )
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise HermesHandoffError("Hermes 交接配置无法读取，请检查 JSON 格式。") from error
    if not isinstance(raw, dict):
        raise HermesHandoffError("Hermes 交接配置必须是一个 JSON 对象。")

    required = (
        "ssh_host",
        "ssh_port",
        "ssh_user",
        "ssh_identity_file",
        "remote_webhook_port",
        "webhook_name",
        "remote_secret_path",
        "excluded_account_names",
        "connect_timeout_seconds",
        "request_timeout_seconds",
    )
    if any(key not in raw for key in required):
        raise HermesHandoffError("Hermes 交接配置缺少必填字段，请从示例文件重新复制。")

    try:
        config = HermesHandoffConfig(
            ssh_host=_required_text(raw["ssh_host"], "ssh_host"),
            ssh_port=_port(raw["ssh_port"], "ssh_port"),
            ssh_user=_required_text(raw["ssh_user"], "ssh_user"),
            ssh_identity_file=Path(
                _required_text(raw["ssh_identity_file"], "ssh_identity_file")
            ).expanduser(),
            remote_webhook_port=_port(
                raw["remote_webhook_port"], "remote_webhook_port"
            ),
            webhook_name=_route_name(raw["webhook_name"]),
            remote_secret_path=_required_text(
                raw["remote_secret_path"], "remote_secret_path"
            ),
            excluded_account_names=_text_set(
                raw["excluded_account_names"], "excluded_account_names"
            ),
            connect_timeout_seconds=_positive_int(
                raw["connect_timeout_seconds"], "connect_timeout_seconds"
            ),
            request_timeout_seconds=_positive_int(
                raw["request_timeout_seconds"], "request_timeout_seconds"
            ),
        )
    except (TypeError, ValueError) as error:
        raise HermesHandoffError("Hermes 交接配置中的端口或文本字段无效。") from error

    if not config.ssh_identity_file.is_file():
        raise HermesHandoffError("SSH 私钥文件不存在，未建立网络连接。")
    return config


def load_run_summary(run_dir: Path) -> dict[str, Any]:
    path = run_dir / "summary.json"
    if not path.is_file():
        raise HermesHandoffError("未找到该运行的 summary.json，无法交接。")
    try:
        summary = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise HermesHandoffError("运行汇总文件无法读取，未发送任何数据。") from error
    if not isinstance(summary, dict):
        raise HermesHandoffError("运行汇总文件结构无效，未发送任何数据。")
    return summary


def build_payload(
    summary: dict[str, Any],
    *,
    allow_incomplete: bool,
    excluded_account_names: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """仅从最终去重结果建立一条批量事件，不读取正文或旧模块。"""

    payload, _filter_report = _build_payload_and_filter_report(
        summary,
        allow_incomplete=allow_incomplete,
        excluded_account_names=excluded_account_names,
    )
    return payload


def _build_payload_and_filter_report(
    summary: dict[str, Any],
    *,
    allow_incomplete: bool,
    excluded_account_names: frozenset[str] = frozenset(),
) -> tuple[dict[str, Any], dict[str, Any]]:
    """交接时应用用户确认的日报排除规则，不修改 Discovery 原始结果。"""

    run_id = _required_text(summary.get("scan_run_id"), "scan_run_id")
    status = _required_text(summary.get("status"), "status")
    failures = summary.get("failed_accounts", [])
    if not isinstance(failures, list):
        raise HermesHandoffError("运行汇总中的失败账号字段无效。")
    complete = status in SUCCESS_SCAN_STATUSES and not failures
    if not complete and not allow_incomplete:
        raise HermesHandoffError(
            "本次扫描不完整，默认不交给 Hermes。确认接受可能遗漏后，请显式使用 --allow-incomplete。"
        )

    raw_articles = summary.get("today_articles", [])
    if not isinstance(raw_articles, list):
        raise HermesHandoffError("运行汇总中的文章列表无效。")

    seen_hashes: set[str] = set()
    articles: list[dict[str, str]] = []
    exclusions: list[dict[str, str]] = []
    for item in raw_articles:
        if not isinstance(item, dict):
            raise HermesHandoffError("运行汇总含有无效文章记录，未发送任何数据。")
        article = {
            "account_name": _required_text(item.get("account_name"), "account_name"),
            "title": _required_text(item.get("title"), "title"),
            "published_at": _required_text(item.get("published_at"), "published_at"),
            "url": _wechat_article_url(item.get("canonical_url")),
            "url_hash": _required_text(item.get("url_hash"), "url_hash"),
        }
        if article["url_hash"] in seen_hashes:
            raise HermesHandoffError("运行汇总存在重复文章指纹，未发送任何数据。")
        seen_hashes.add(article["url_hash"])
        if article["account_name"] in excluded_account_names:
            exclusions.append(
                {
                    "account_name": article["account_name"],
                    "url_hash": article["url_hash"],
                    "reason": HERMES_EXCLUSION_REASON,
                }
            )
            continue
        articles.append(article)

    payload = {
        "event_type": EVENT_TYPE,
        "source": "wechat-brand-monitor",
        "run_id": run_id,
        "business_date": _required_text(summary.get("business_date"), "business_date"),
        "scan_status": status,
        "incomplete": not complete,
        "failed_account_count": len(failures),
        "article_count": len(articles),
        "articles": articles,
    }
    filter_report = {
        "run_id": run_id,
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source_article_count": len(raw_articles),
        "submitted_article_count": len(articles),
        "excluded_article_count": len(exclusions),
        "exclusions": exclusions,
    }
    return payload, filter_report


def submit_run(
    run_dir: Path,
    *,
    config_path: Path = DEFAULT_CONFIG_PATH,
    allow_incomplete: bool = False,
) -> HandoffResult:
    """通过一次短时 SSH 隧道提交一个已落盘的运行结果。"""

    summary = load_run_summary(run_dir)
    config: HermesHandoffConfig | None = None
    excluded_account_names = frozenset()
    if summary.get("today_articles"):
        config = load_config(config_path)
        excluded_account_names = config.excluded_account_names
    payload, filter_report = _build_payload_and_filter_report(
        summary,
        allow_incomplete=allow_incomplete,
        excluded_account_names=excluded_account_names,
    )
    receipt_path = run_dir / RECEIPT_FILENAME
    filter_report_path = run_dir / FILTER_REPORT_FILENAME
    _ensure_not_already_delivered(receipt_path, payload["run_id"])
    _write_filter_report(filter_report_path, filter_report)
    if not payload["articles"]:
        # 空批次不应交给具备搜索能力的 Agent，避免它擅自运行别的历史任务。
        _write_receipt(
            receipt_path,
            _receipt_payload(
                payload,
                payload_hash=_payload_hash(payload),
                state="skipped_no_articles",
            ),
        )
        return HandoffResult(
            run_id=payload["run_id"],
            article_count=0,
            receipt_path=receipt_path,
            filter_report_path=filter_report_path,
            response_status=None,
            skipped_no_articles=True,
        )
    if config is None:
        config = load_config(config_path)
    secret = _read_remote_secret(config)
    payload_bytes = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    payload_hash = hashlib.sha256(payload_bytes).hexdigest()

    _write_receipt(
        receipt_path,
        _receipt_payload(
            payload,
            payload_hash=payload_hash,
            state="request_started",
        ),
    )
    try:
        with _SshTunnel(config) as tunnel:
            status = _post_webhook(
                tunnel.local_url,
                payload_bytes=payload_bytes,
                secret=secret,
                event_type=EVENT_TYPE,
                timeout_seconds=config.request_timeout_seconds,
            )
    except _TunnelOpenError as error:
        _write_receipt(
            receipt_path,
            _receipt_payload(
                payload,
                payload_hash=payload_hash,
                state="failed_before_request",
                error=str(error),
            ),
        )
        raise HermesHandoffError("SSH 隧道未建立，未向 Hermes 发送数据。") from error
    except (HTTPError, URLError, TimeoutError, OSError) as error:
        # 只要 HTTP 请求已经开始，远端是否实际收到了完整正文就不能由本机推断。
        _write_receipt(
            receipt_path,
            _receipt_payload(
                payload,
                payload_hash=payload_hash,
                state="unknown_delivery",
                error=_safe_network_error(error),
            ),
        )
        raise HermesHandoffError(
            "交接结果未知，已停止自动重试以避免日报重复。请人工确认 Hermes 后再处理。"
        ) from error

    _write_receipt(
        receipt_path,
        _receipt_payload(
            payload,
            payload_hash=payload_hash,
            state="delivered",
            response_status=status,
        ),
    )
    return HandoffResult(
        run_id=payload["run_id"],
        article_count=len(payload["articles"]),
        receipt_path=receipt_path,
        filter_report_path=filter_report_path,
        response_status=status,
    )


def _post_webhook(
    url: str,
    *,
    payload_bytes: bytes,
    secret: str,
    event_type: str,
    timeout_seconds: int,
) -> int:
    signature = hmac.new(secret.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()
    request = Request(
        url,
        data=payload_bytes,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "X-Hub-Signature-256": f"sha256={signature}",
            "X-GitHub-Event": event_type,
        },
        method="POST",
    )
    with urlopen(request, timeout=timeout_seconds) as response:
        # 不读取或写入响应正文：日报内容只应由 Hermes 发送到飞书。
        response.read(0)
        return int(response.status)


class _TunnelOpenError(RuntimeError):
    pass


class _SshTunnel:
    def __init__(self, config: HermesHandoffConfig) -> None:
        self.config = config
        self.process: subprocess.Popen[str] | None = None
        self.local_port = _reserve_local_port()

    @property
    def local_url(self) -> str:
        route = quote(self.config.webhook_name, safe="")
        return f"http://127.0.0.1:{self.local_port}/webhooks/{route}"

    def __enter__(self) -> _SshTunnel:
        ssh = shutil.which("ssh.exe") or shutil.which("ssh")
        if not ssh:
            raise _TunnelOpenError("Windows OpenSSH 不可用")
        forward = (
            f"127.0.0.1:{self.local_port}:127.0.0.1:"
            f"{self.config.remote_webhook_port}"
        )
        command = [
            ssh,
            "-N",
            "-i",
            str(self.config.ssh_identity_file),
            "-p",
            str(self.config.ssh_port),
            "-L",
            forward,
            "-o",
            "BatchMode=yes",
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            f"ConnectTimeout={self.config.connect_timeout_seconds}",
            f"{self.config.ssh_user}@{self.config.ssh_host}",
        ]
        self.process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + self.config.connect_timeout_seconds
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                detail = (self.process.stderr.read() if self.process.stderr else "").strip()
                raise _TunnelOpenError(detail or "SSH 已提前退出")
            try:
                with socket.create_connection(("127.0.0.1", self.local_port), timeout=0.2):
                    return self
            except OSError:
                time.sleep(0.1)
        raise _TunnelOpenError("等待 SSH 隧道超时")

    def __exit__(self, _exc_type: object, _exc: object, _traceback: object) -> None:
        if not self.process or self.process.poll() is not None:
            return
        self.process.terminate()
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=3)


def _read_remote_secret(config: HermesHandoffConfig) -> str:
    """密钥只在 SSH 加密连接和当前进程内存中短暂存在。"""

    ssh = shutil.which("ssh.exe") or shutil.which("ssh")
    if not ssh:
        raise HermesHandoffError("Windows OpenSSH 不可用，未建立网络连接。")
    command = [
        ssh,
        "-i",
        str(config.ssh_identity_file),
        "-p",
        str(config.ssh_port),
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={config.connect_timeout_seconds}",
        f"{config.ssh_user}@{config.ssh_host}",
        f"cat {config.remote_secret_path}",
    ]
    try:
        completed = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=config.connect_timeout_seconds + 3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise HermesHandoffError("无法通过 SSH 读取 Webhook 密钥，未发送任何数据。") from error
    secret = completed.stdout.strip()
    if completed.returncode != 0 or len(secret) < 32:
        raise HermesHandoffError("无法通过 SSH 读取 Webhook 密钥，未发送任何数据。")
    return secret


def _ensure_not_already_delivered(receipt_path: Path, run_id: str) -> None:
    if not receipt_path.is_file():
        return
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise HermesHandoffError("已有交接回执无法读取，为避免重复发送已停止。") from error
    if receipt.get("run_id") != run_id:
        raise HermesHandoffError("交接回执与当前运行不一致，为避免重复发送已停止。")
    state = receipt.get("state")
    if state == "delivered":
        raise HermesHandoffError("本次运行已经成功交给 Hermes，不会重复发送。")
    if state == "skipped_no_articles":
        raise HermesHandoffError("本次运行没有最终文章，不会触发 Hermes。")
    if state in {"request_started", "unknown_delivery", "rejected_by_gateway"}:
        raise HermesHandoffError("上一轮交接结果未确认，为避免重复发送已停止。")


def _receipt_payload(
    payload: dict[str, Any],
    *,
    payload_hash: str,
    state: str,
    response_status: int | None = None,
    error: str = "",
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "run_id": payload["run_id"],
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "state": state,
        "payload_sha256": payload_hash,
        "article_count": payload["article_count"],
        "scan_status": payload["scan_status"],
        "incomplete": payload["incomplete"],
    }
    if response_status is not None:
        result["response_status"] = response_status
    if error:
        result["error"] = error[:500]
    return result


def _payload_hash(payload: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _write_receipt(path: Path, receipt: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temp_path.replace(path)


def _write_filter_report(path: Path, report: dict[str, Any]) -> None:
    """过滤回执不得保存 URL、标题或正文，以免扩大本地敏感数据副本。"""

    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temp_path.replace(path)


def _reserve_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(field)
    return value.strip()


def _text_set(value: Any, field: str) -> frozenset[str]:
    if not isinstance(value, list):
        raise ValueError(field)
    return frozenset(_required_text(item, field) for item in value)


def _positive_int(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise ValueError(field)
    result = int(value)
    if result <= 0:
        raise ValueError(field)
    return result


def _port(value: Any, field: str) -> int:
    result = _positive_int(value, field)
    if result > 65535:
        raise ValueError(field)
    return result


def _route_name(value: Any) -> str:
    name = _required_text(value, "webhook_name")
    if not all(character.islower() or character.isdigit() or character == "-" for character in name):
        raise ValueError("webhook_name")
    return name


def _wechat_article_url(value: Any) -> str:
    url = _required_text(value, "canonical_url")
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.netloc.lower() != "mp.weixin.qq.com":
        raise HermesHandoffError("运行汇总含有非微信公众号 HTTPS URL，未发送任何数据。")
    return url


def _safe_network_error(error: BaseException) -> str:
    if isinstance(error, HTTPError):
        return f"HTTP {error.code}"
    if isinstance(error, URLError):
        return "URL 网络连接失败"
    if isinstance(error, TimeoutError):
        return "网络请求超时"
    return type(error).__name__


def config_as_dict(config: HermesHandoffConfig) -> dict[str, object]:
    """测试和诊断使用；不包含 HMAC 密钥。"""

    result = asdict(config)
    result["ssh_identity_file"] = str(config.ssh_identity_file)
    return result
