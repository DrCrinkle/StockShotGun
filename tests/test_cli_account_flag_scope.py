"""`--account` must be refused by every command that does not honor it.

`_add_shared_cli_args` used to declare `--account` on the shared parent, so all
eleven subparsers inherited it and only `buy`/`sell` ever read it. `batch`
(`--from-file`) and `automate` are real-money paths: they accepted an account
scope and placed estate-wide anyway. Final review I4 — accepted-and-dropped is
the failure mode this branch exists to remove, not one to ship.

Two mechanisms, because there are two ways the flag can arrive:
  * AFTER a subcommand -> only buy/sell declare it, so argparse rejects it.
  * BEFORE a subcommand, or with no subcommand at all (`--from-file` batch,
    or the TUI) -> the root parser accepts it so `_reject_unhonored_account`
    can refuse it BY NAME. Left undeclared at the root, argparse swallows the
    value as the `action` positional and reports an invalid-choice error that
    never mentions --account. The guard runs from both `main` (the TUI never
    reaches `run_cli`) and `run_cli`.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import main  # noqa: E402
from cli_runtime import CliRuntimeError, ExitCode  # noqa: E402

# Every subcommand that does NOT read args.account, with the positionals each
# needs to parse at all.
UNHONORED = [
    ("setup", []),
    ("webull-token", []),
    ("fidelity-login", []),
    ("holdings", ["TSLA"]),
    ("health", []),
    ("automate", []),
    ("sweep", ["KAPA"]),
    ("signals", ["list"]),
    ("status", []),
]


@pytest.fixture
def parser():
    return main._build_parser()


@pytest.mark.parametrize("action,positionals", UNHONORED)
def test_account_after_an_unhonored_subcommand_is_a_parse_error(
    parser, action, positionals
):
    with pytest.raises(SystemExit) as excinfo:
        parser.parse_args([action, *positionals, "--account", "Fennel:X"])
    assert excinfo.value.code == int(ExitCode.INVALID_ARGS)


@pytest.mark.parametrize("action,positionals", UNHONORED)
def test_account_before_an_unhonored_subcommand_is_refused_by_name(
    parser, action, positionals
):
    args = parser.parse_args(["--account", "Fennel:X", action, *positionals])
    with pytest.raises(CliRuntimeError) as excinfo:
        main._reject_unhonored_account(args)
    assert excinfo.value.exit_code == ExitCode.INVALID_ARGS
    assert "--account" in str(excinfo.value)
    assert action in str(excinfo.value)


def test_account_on_the_batch_path_is_refused_by_name(parser):
    """`--from-file` takes no subcommand, so argparse alone cannot catch it."""
    args = parser.parse_args(["--from-file", "orders.json", "--account", "Fennel:X"])
    with pytest.raises(CliRuntimeError) as excinfo:
        main._reject_unhonored_account(args)
    assert excinfo.value.exit_code == ExitCode.INVALID_ARGS
    assert "batch" in str(excinfo.value)


@pytest.mark.parametrize("action", ["buy", "sell"])
def test_buy_and_sell_accept_account_in_either_position(parser, action):
    after = parser.parse_args([action, "1", "KAPA", "--account", "Fennel:X"])
    assert after.account == ["Fennel:X"]
    main._reject_unhonored_account(after)  # must not raise

    # The trade subparser's default is SUPPRESS precisely so it does not
    # overwrite a value the root parser already parsed.
    before = parser.parse_args(["--account", "Fennel:X", action, "1", "KAPA"])
    assert before.account == ["Fennel:X"]
    main._reject_unhonored_account(before)


@pytest.mark.parametrize("action", ["buy", "sell"])
def test_omitting_account_leaves_it_unset(parser, action):
    args = parser.parse_args([action, "1", "KAPA"])
    assert getattr(args, "account", None) is None
    main._reject_unhonored_account(args)


def test_account_with_no_action_at_all_is_refused(parser):
    """The TUI path. `main` reaches it without going through `run_cli`, so the
    guard has to run in both places."""
    args = parser.parse_args(["--account", "Fennel:X"])
    with pytest.raises(CliRuntimeError) as excinfo:
        main._reject_unhonored_account(args)
    assert excinfo.value.exit_code == ExitCode.INVALID_ARGS
    assert "TUI" in str(excinfo.value)


def test_account_with_buy_plus_from_file_is_refused_as_batch(parser):
    """`--from-file` outranks the action in `run_cli`'s dispatch: `buy` with
    `--from-file` routes to `_run_batch_from_file` and never reaches
    `run_trade`. So buy/sell are account-aware only when they execute as a
    trade — otherwise this is precisely the accepted-and-dropped batch case."""
    args = parser.parse_args(
        ["buy", "1", "KAPA", "--from-file", "orders.json", "--account", "Fennel:X"]
    )
    with pytest.raises(CliRuntimeError) as excinfo:
        main._reject_unhonored_account(args)
    assert excinfo.value.exit_code == ExitCode.INVALID_ARGS
    assert "batch" in str(excinfo.value)
