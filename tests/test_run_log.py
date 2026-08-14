import json
from pathlib import Path
import tempfile
import unittest

from src.wechat_monitor.run_log import RunEventLog


class RunEventLogTests(unittest.TestCase):
    def test_exception_event_contains_local_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            log = RunEventLog(path)
            try:
                raise OSError(22, "invalid argument")
            except OSError as error:
                log.record_exception(
                    event="scan_stopped",
                    error=error,
                    retryable=True,
                    recovery_action="恢复同一任务",
                )

            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["error_type"], "OSError")
            self.assertIn("OSError", payload["details"]["traceback"])
            self.assertIn("invalid argument", payload["details"]["traceback"])


if __name__ == "__main__":
    unittest.main()
