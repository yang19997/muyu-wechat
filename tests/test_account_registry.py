"""废弃账号名单模块的回归测试；只使用虚构样本，不读取个人账号名单。"""

from pathlib import Path
import unittest

from src.wechat_monitor.account_registry import AccountRegistry


FIXTURE_PATH = Path(__file__).parent / "fixtures" / "target_accounts_sample.json"


class AccountRegistryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = AccountRegistry.from_file(FIXTURE_PATH)

    def test_confirmed_alias_and_wechat_id_match_target(self) -> None:
        account = self.registry.match(
            display_name="Example Alias",
            wechat_id="example-publisher",
            object_type="official_account",
        )
        self.assertIsNotNone(account)
        self.assertEqual(account.canonical_name, "Example Publisher")

    def test_same_name_group_is_not_a_public_account(self) -> None:
        account = self.registry.match(
            display_name="Example Publisher",
            object_type="group",
        )
        self.assertIsNone(account)

    def test_similar_irrelevant_account_is_not_matched(self) -> None:
        account = self.registry.match(
            display_name="Example Publisher Fan Group",
            object_type="service_account",
        )
        self.assertIsNone(account)

    def test_wrong_wechat_id_overrides_matching_display_name(self) -> None:
        account = self.registry.match(
            display_name="Example Publisher",
            wechat_id="not-the-confirmed-id",
            object_type="official_account",
        )
        self.assertIsNone(account)

    def test_confirmed_display_name_can_match_when_id_is_unavailable(self) -> None:
        account = self.registry.match(
            display_name="Example Alias",
            object_type="service_account",
        )
        self.assertIsNotNone(account)
        self.assertEqual(account.canonical_name, "Example Publisher")

    def test_all_sample_accounts_match_by_wechat_id(self) -> None:
        for target in self.registry.accounts:
            with self.subTest(account=target.canonical_name):
                account = self.registry.match(
                    display_name=target.display_names[0],
                    wechat_id=target.wechat_id,
                    object_type="official_account",
                )
                self.assertEqual(account, target)

    def test_irrelevant_accounts_are_ignored(self) -> None:
        for display_name in ("Example Fan Group", "Another Publisher", "Robot Account"):
            with self.subTest(account=display_name):
                account = self.registry.match(
                    display_name=display_name,
                    object_type="official_account",
                )
                self.assertIsNone(account)


if __name__ == "__main__":
    unittest.main()
