"""本地运行事件日志。

日志只保存步骤、错误类型和恢复动作，不保存文章正文、原始剪贴板或敏感 URL。
"""

from datetime import datetime
import json
from pathlib import Path
import traceback
from typing import Any


class RunEventLog:
    """以 JSON Lines 追加运行事件，程序中断后仍能逐条复盘。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def record(
        self,
        *,
        event: str,
        message: str,
        severity: str = "info",
        account_key: str = "",
        error_type: str = "",
        cause: str = "",
        retryable: bool | None = None,
        recovery_action: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "observed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "event": event,
            "severity": severity,
            "account_key": account_key,
            "message": message,
            "error_type": error_type,
            "cause": cause,
            "retryable": retryable,
            "recovery_action": recovery_action,
        }
        if details:
            payload["details"] = details

        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
            handle.flush()

    def record_exception(
        self,
        *,
        event: str,
        error: Exception,
        account_key: str = "",
        retryable: bool,
        recovery_action: str,
    ) -> None:
        cause = str(error.__cause__) if error.__cause__ is not None else ""
        trace_text = "".join(
            traceback.format_exception(type(error), error, error.__traceback__)
        )[-8000:]
        self.record(
            event=event,
            severity="error",
            account_key=account_key,
            message=str(error),
            error_type=type(error).__name__,
            cause=cause,
            retryable=retryable,
            recovery_action=recovery_action,
            details={"traceback": trace_text} if trace_text else None,
        )
