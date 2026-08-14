"""Discovery 扫描任务的本地断点。"""

from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import tempfile
import time


STATE_VERSION = 6
# 版本 10：today 任务跨零点后，历史页“昨天”仍表示启动业务日。旧断点
# 保留但拒绝直接恢复，避免把旧的零点停止语义混入新任务。
SCAN_POLICY_VERSION = 10
SCAN_MODE_TODAY = "today"
SCAN_SCOPE_FULL = "full"
SCAN_SCOPE_UNTIL_ACCOUNT = "until_account"
SCAN_SCOPE_RANGE = "range"
ATOMIC_REPLACE_ATTEMPTS = 5
ATOMIC_REPLACE_RETRY_SECONDS = 0.05


class ScanStateError(RuntimeError):
    """断点损坏、策略过期或与当前微信账号不匹配。"""


@dataclass
class ScanState:
    """一次扫描任务可以安全恢复所需的状态。"""

    run_id: str
    owner_profile_hash: str
    expected_account_count: int
    business_date: str
    owner_identity_status: str = "unverified"
    scan_mode: str = SCAN_MODE_TODAY
    scan_scope: str = SCAN_SCOPE_FULL
    start_display_name: str = ""
    start_account_key: str = ""
    start_observed_display_name: str = ""
    stop_after_display_name: str = ""
    stop_after_account_key: str = ""
    stop_after_observed_display_name: str = ""
    stop_after_completed: bool = False
    status: str = "running"
    completed_account_keys: list[str] = field(default_factory=list)
    failed_accounts: list[dict[str, object]] = field(default_factory=list)
    row_signature_to_account_key: dict[str, str] = field(default_factory=dict)
    observed_row_signatures: list[str] = field(default_factory=list)
    # 账号行的观察证据与身份结果分开保存，避免只剩“总数差额”而无法复盘缺口。
    visual_row_evidence: dict[str, dict[str, object]] = field(default_factory=dict)
    initial_visible_row_signatures: list[str] = field(default_factory=list)
    last_visible_anchors: list[str] = field(default_factory=list)
    last_completed_account_key: str = ""
    account_progress: dict[str, dict[str, object]] = field(default_factory=dict)
    observed_url_hashes: list[str] = field(default_factory=list)
    started_at: str = ""
    updated_at: str = ""
    state_version: int = STATE_VERSION
    scan_policy_version: int = SCAN_POLICY_VERSION


class ScanStateStore:
    """用临时文件 + 原子替换保存断点，避免断电留下半个 JSON。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def _preserve_previous_state(self) -> None:
        """新任务覆盖当前指针前，把旧断点复制到对应运行目录。"""

        if not self.path.exists():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            run_id = str(payload.get("run_id", "unknown-run"))
            version = payload.get("state_version", payload.get("version", "unknown"))
        except (json.JSONDecodeError, OSError):
            run_id = "unreadable-state"
            version = "unknown"

        safe_run_id = "".join(
            character if character.isalnum() or character in "-_" else "_"
            for character in run_id
        )
        archive = (
            self.path.parent
            / "runs"
            / safe_run_id
            / f"checkpoint-state-v{version}.json"
        )
        if archive.exists():
            return
        archive.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self.path, archive)

    def create(
        self,
        *,
        run_id: str,
        owner_profile_hash: str,
        expected_account_count: int,
        business_date: str,
        owner_identity_status: str = "unverified",
        scan_mode: str = SCAN_MODE_TODAY,
        scan_scope: str = SCAN_SCOPE_FULL,
        start_display_name: str = "",
        stop_after_display_name: str = "",
        initial_visible_row_signatures: list[str] | None = None,
    ) -> ScanState:
        if not owner_profile_hash:
            raise ScanStateError("缺少当前微信账号身份指纹")
        if expected_account_count <= 0:
            raise ScanStateError("通讯录账号数量必须大于 0")
        if scan_mode != SCAN_MODE_TODAY:
            raise ScanStateError("当前版本只实现 today 扫描模式")
        if not business_date:
            raise ScanStateError("today 扫描缺少业务日期")
        if scan_scope not in {SCAN_SCOPE_FULL, SCAN_SCOPE_UNTIL_ACCOUNT, SCAN_SCOPE_RANGE}:
            raise ScanStateError("未知的账号扫描范围")
        if scan_scope == SCAN_SCOPE_UNTIL_ACCOUNT and not stop_after_display_name.strip():
            raise ScanStateError("有界测试缺少终点账号显示名称")
        if scan_scope == SCAN_SCOPE_RANGE and (
            not start_display_name.strip() or not stop_after_display_name.strip()
        ):
            raise ScanStateError("范围扫描缺少开头或结尾账号显示名称")
        if scan_scope == SCAN_SCOPE_FULL and (start_display_name or stop_after_display_name):
            raise ScanStateError("全量任务不能携带有界测试终点")
        if scan_scope == SCAN_SCOPE_UNTIL_ACCOUNT and start_display_name:
            raise ScanStateError("有界测试不能携带开头账号显示名称")

        self._preserve_previous_state()
        state = ScanState(
            run_id=run_id,
            owner_profile_hash=owner_profile_hash,
            owner_identity_status=owner_identity_status,
            expected_account_count=expected_account_count,
            business_date=business_date,
            scan_mode=scan_mode,
            scan_scope=scan_scope,
            start_display_name=start_display_name.strip(),
            stop_after_display_name=stop_after_display_name.strip(),
            initial_visible_row_signatures=list(initial_visible_row_signatures or []),
            started_at=datetime.now().astimezone().isoformat(timespec="seconds"),
        )
        self.save(state)
        return state

    def load(
        self,
        *,
        owner_profile_hash: str,
        business_date: str | None = None,
        scan_mode: str = SCAN_MODE_TODAY,
        scan_scope: str = SCAN_SCOPE_FULL,
        start_display_name: str = "",
        stop_after_display_name: str = "",
        allow_owner_hash_mismatch: bool = False,
    ) -> ScanState:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError as error:
            raise ScanStateError("没有可恢复的扫描断点") from error
        except (json.JSONDecodeError, OSError) as error:
            raise ScanStateError("扫描断点无法读取") from error

        actual_state_version = payload.get("state_version", payload.get("version"))
        if actual_state_version != STATE_VERSION:
            raise ScanStateError(
                f"扫描断点版本 {actual_state_version} 不兼容当前版本 "
                f"{STATE_VERSION}；旧任务已保留，但不能直接恢复"
            )
        actual_policy_version = payload.get("scan_policy_version")
        if actual_policy_version != SCAN_POLICY_VERSION:
            raise ScanStateError(
                f"扫描策略版本 {actual_policy_version} 不兼容当前版本 "
                f"{SCAN_POLICY_VERSION}；不能混用旧发现边界"
            )
        if (
            payload.get("owner_profile_hash") != owner_profile_hash
            and not allow_owner_hash_mismatch
        ):
            raise ScanStateError("当前微信账号与扫描断点不匹配")
        if payload.get("scan_mode") != scan_mode:
            raise ScanStateError("扫描模式与断点不匹配")
        if payload.get("scan_scope") != scan_scope:
            raise ScanStateError("账号扫描范围与断点不匹配")
        if payload.get("start_display_name", "") != start_display_name.strip():
            raise ScanStateError("开头账号与断点不匹配")
        if payload.get("stop_after_display_name", "") != stop_after_display_name.strip():
            raise ScanStateError("有界测试终点与断点不匹配")
        if business_date is not None and payload.get("business_date") != business_date:
            raise ScanStateError("today 断点属于另一个业务日期，不能跨日恢复")

        try:
            return ScanState(**payload)
        except TypeError as error:
            raise ScanStateError("扫描断点字段不完整") from error

    def save(self, state: ScanState) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        state.updated_at = datetime.now().astimezone().isoformat(timespec="seconds")
        serialized = json.dumps(asdict(state), ensure_ascii=False, indent=2) + "\n"

        # 临时文件必须和目标文件在同一目录，os.replace 才能保持原子性。
        descriptor, temp_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.",
            suffix=".tmp",
            dir=self.path.parent,
            text=True,
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            for attempt in range(ATOMIC_REPLACE_ATTEMPTS):
                try:
                    os.replace(temp_name, self.path)
                    break
                except PermissionError:
                    if attempt + 1 >= ATOMIC_REPLACE_ATTEMPTS:
                        raise
                    # Windows 读取方可能在极短时间内不允许替换文件。只重试
                    # 原子替换，不重新写内容，避免生成部分断点。
                    time.sleep(ATOMIC_REPLACE_RETRY_SECONDS * (attempt + 1))
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)

    def record_row_identity(
        self,
        state: ScanState,
        *,
        row_signature: str,
        account_key: str,
    ) -> None:
        state.row_signature_to_account_key[row_signature] = account_key
        if row_signature not in state.observed_row_signatures:
            state.observed_row_signatures.append(row_signature)
        evidence = state.visual_row_evidence.setdefault(row_signature, {})
        evidence.update({"identity_status": "identified", "account_key": account_key})
        self.save(state)

    def record_visible_rows(
        self,
        state: ScanState,
        *,
        rows: list[dict[str, object]],
        viewport_sequence: int,
    ) -> None:
        """保存本次截图识别到的账号行，不把 OCR 行直接当作账号身份。"""

        observed_at = datetime.now().astimezone().isoformat(timespec="seconds")
        for row in rows:
            signature = str(row.get("visual_key", ""))
            if not signature:
                continue
            if signature not in state.observed_row_signatures:
                state.observed_row_signatures.append(signature)
            evidence = state.visual_row_evidence.setdefault(signature, {})
            evidence.update(
                {
                    "display_name": str(row.get("display_name", "")),
                    "visual_key": signature,
                    "center_y": row.get("center_y"),
                    "observed_at": observed_at,
                    "viewport_sequence": viewport_sequence,
                }
            )
            evidence.setdefault("identity_status", "observed")
        self.save(state)

    def resolve_visual_failure(
        self,
        state: ScanState,
        *,
        row_signature: str,
    ) -> None:
        """资料页重试成功后，清除此前仅按视觉行保存的临时失败。"""

        temporary_key = f"visual:{row_signature}"
        state.failed_accounts = [
            item
            for item in state.failed_accounts
            if item.get("account_key") != temporary_key
        ]
        state.account_progress.pop(temporary_key, None)
        self.save(state)

    def record_observed_row(
        self,
        state: ScanState,
        *,
        row_signature: str,
    ) -> None:
        """即使资料读取失败，该账号行也已被观察，不能在本轮反复点击。"""

        if row_signature not in state.observed_row_signatures:
            state.observed_row_signatures.append(row_signature)
        state.visual_row_evidence.setdefault(row_signature, {}).setdefault(
            "identity_status", "observed"
        )
        self.save(state)

    def record_list_cursor(
        self,
        state: ScanState,
        *,
        visible_anchors: list[str],
    ) -> None:
        state.last_visible_anchors = visible_anchors[-2:]
        self.save(state)

    def begin_account(
        self,
        state: ScanState,
        *,
        account_key: str,
        active_date_label: str = "",
        card_cursor: str = "",
    ) -> None:
        state.account_progress[account_key] = {
            "status": "running",
            "active_date_label": active_date_label,
            "card_cursor": card_cursor,
            "observed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        self.save(state)

    def complete_account(
        self,
        state: ScanState,
        *,
        account_key: str,
        visible_anchors: list[str],
        url_hashes: list[str] | None = None,
    ) -> None:
        if account_key not in state.completed_account_keys:
            state.completed_account_keys.append(account_key)
        state.failed_accounts = [
            item for item in state.failed_accounts if item.get("account_key") != account_key
        ]
        state.last_visible_anchors = visible_anchors[-2:]
        state.last_completed_account_key = account_key
        state.account_progress[account_key] = {
            **state.account_progress.get(account_key, {}),
            "status": "completed",
            "completed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        for url_hash in url_hashes or []:
            if url_hash not in state.observed_url_hashes:
                state.observed_url_hashes.append(url_hash)
        self.save(state)

    def record_failure(
        self,
        state: ScanState,
        *,
        account_key: str,
        display_name: str,
        error: str,
        visible_anchors: list[str],
        error_type: str = "",
        retry_count: int = 0,
    ) -> None:
        state.failed_accounts = [
            item for item in state.failed_accounts if item.get("account_key") != account_key
        ]
        state.failed_accounts.append(
            {
                "account_key": account_key,
                "display_name": display_name,
                "error": error,
                "error_type": error_type,
                "retry_count": retry_count,
                "observed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            }
        )
        state.last_visible_anchors = visible_anchors[-2:]
        state.account_progress[account_key] = {
            **state.account_progress.get(account_key, {}),
            "status": "needs_manual_recovery",
            "error": error,
        }
        if account_key.startswith("visual:"):
            signature = account_key.removeprefix("visual:")
            evidence = state.visual_row_evidence.setdefault(signature, {})
            evidence.update(
                {
                    "identity_status": "profile_read_failed",
                    "failure_reason": error,
                    "display_name": display_name,
                    "visual_key": signature,
                }
            )
        self.save(state)
