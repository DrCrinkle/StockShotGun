"""Parsing for the --account selector (spec: specs/account-scoped-brokers.md)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cli.account_selector import AccountSelectorError, parse_account_selectors  # noqa: E402


class ParseAccountSelectorsTest(unittest.TestCase):
    def test_none_and_empty_mean_no_filter(self):
        self.assertEqual(parse_account_selectors(None), {})
        self.assertEqual(parse_account_selectors([]), {})

    def test_single_selector(self):
        self.assertEqual(
            parse_account_selectors(["SoFi:ACCT1001"]), {"SoFi": ["ACCT1001"]}
        )

    def test_multiple_accounts_at_one_broker_group_together(self):
        self.assertEqual(
            parse_account_selectors(["SoFi:ACCT1001", "SoFi:ACCT1002"]),
            {"SoFi": ["ACCT1001", "ACCT1002"]},
        )

    def test_multiple_brokers(self):
        self.assertEqual(
            parse_account_selectors(["SoFi:ACCT1001", "Fennel:acct0001"]),
            {"SoFi": ["ACCT1001"], "Fennel": ["acct0001"]},
        )

    def test_duplicates_are_collapsed_preserving_order(self):
        self.assertEqual(
            parse_account_selectors(["SoFi:b", "SoFi:a", "SoFi:b"]),
            {"SoFi": ["b", "a"]},
        )

    def test_surrounding_whitespace_is_tolerated(self):
        self.assertEqual(
            parse_account_selectors([" SoFi : ACCT1001 "]), {"SoFi": ["ACCT1001"]}
        )

    def test_bare_account_id_is_rejected_as_ambiguous(self):
        # Webull keys holdings profile:account_id precisely because ids collide.
        with self.assertRaises(AccountSelectorError) as ctx:
            parse_account_selectors(["ACCT1001"])
        self.assertIn("Broker:account_id", str(ctx.exception))

    def test_empty_broker_is_rejected(self):
        with self.assertRaises(AccountSelectorError):
            parse_account_selectors([":ACCT1001"])

    def test_empty_account_is_rejected(self):
        with self.assertRaises(AccountSelectorError):
            parse_account_selectors(["SoFi:"])

    def test_account_ids_containing_a_colon_are_preserved(self):
        # Webull's own "profile:account_id" form must survive the split.
        self.assertEqual(
            parse_account_selectors(["Webull:main:U123"]), {"Webull": ["main:U123"]}
        )

    def test_error_names_the_offending_value(self):
        with self.assertRaises(AccountSelectorError) as ctx:
            parse_account_selectors(["nonsense"])
        self.assertIn("nonsense", str(ctx.exception))


class AccountFlagParsingTest(unittest.TestCase):
    """The flag exists, appends, and defaults to None (meaning every account)."""

    def _parse(self, argv):
        import main  # type: ignore[import-untyped]

        parser = main._build_parser()
        return parser.parse_args(argv)

    def test_account_flag_defaults_to_none(self):
        args = self._parse(["buy", "1", "KAPA"])
        self.assertIsNone(getattr(args, "account", None))

    def test_account_flag_appends(self):
        args = self._parse(
            ["buy", "1", "KAPA", "--account", "SoFi:A1", "--account", "SoFi:A2"]
        )
        self.assertEqual(args.account, ["SoFi:A1", "SoFi:A2"])

    def test_account_flag_coexists_with_broker(self):
        args = self._parse(
            ["buy", "1", "KAPA", "--broker", "SoFi", "--account", "SoFi:A1"]
        )
        self.assertEqual(args.broker, ["SoFi"])
        self.assertEqual(args.account, ["SoFi:A1"])


if __name__ == "__main__":
    unittest.main()
