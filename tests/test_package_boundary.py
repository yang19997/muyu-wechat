"""验证当前包入口不会重新暴露废弃方案。"""

import ast
from pathlib import Path
import unittest

import src.wechat_monitor as package


class PackageBoundaryTests(unittest.TestCase):
    def test_legacy_prototypes_are_not_public_package_exports(self) -> None:
        legacy_names = (
            "AccountRegistry",
            "TargetAccount",
            "FilterDecision",
            "evaluate_title",
            "ArticleObservation",
            "build_hermes_payload",
        )

        self.assertEqual(package.__all__, ())
        for name in legacy_names:
            with self.subTest(name=name):
                self.assertFalse(hasattr(package, name))

    def test_active_discovery_modules_do_not_import_legacy_prototypes(self) -> None:
        active_files = (
            "cli.py",
            "discovery_runner.py",
            "screen_reader.py",
            "history_reader.py",
            "windows_adapter.py",
            "forward_cursor.py",
            "scan_state.py",
            "run_log.py",
            "article_identity.py",
            "clipboard_guard.py",
        )
        legacy_modules = {
            "account_registry",
            "filters",
            "hermes_payload",
            "models",
        }
        source_dir = Path("src/wechat_monitor")

        for filename in active_files:
            tree = ast.parse(
                (source_dir / filename).read_text(encoding="utf-8"),
                filename=filename,
            )
            imported_modules = {
                name.name.split(".")[-1]
                for node in ast.walk(tree)
                if isinstance(node, ast.Import)
                for name in node.names
            }
            imported_modules.update(
                (node.module or "").split(".")[-1]
                for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom)
            )
            with self.subTest(filename=filename):
                self.assertTrue(legacy_modules.isdisjoint(imported_modules))


if __name__ == "__main__":
    unittest.main()
