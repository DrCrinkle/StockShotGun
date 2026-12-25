"""`--account` must be refused by every command that does not honor it.

`batch` (`--from-file`) and `automate` place real orders: an account scope they
accepted and dropped would place estate-wide.

Two mechanisms, because there are two ways the flag can arrive:
  * AFTER a subcommand -> only buy/sell declare it, so argparse rejects it.
  * BEFORE a subcommand, or with no subcommand at all (`--from-file` batch,
    or the TUI) -> the root parser accepts it so `reject_unhonored_account`
    can refuse it BY NAME. Left undeclared at the root, argparse swallows the
    value as the `action` positional and reports an invalid-choice error that
    never mentions --account. `main` runs the guard before choosing between the
    TUI and `run_cli`.
"""

from __future__ import annotations


import pytest

import main
from cli_runtime import CliRuntimeError, ExitCode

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
    return main.build_parser()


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
        main.reject_unhonored_account(args)
    assert excinfo.value.exit_code == ExitCode.INVALID_ARGS
    assert "--account" in str(excinfo.value)
    assert action in str(excinfo.value)


def test_account_on_the_batch_path_is_refused_by_name(parser):
    """`--from-file` takes no subcommand, so argparse alone cannot catch it."""
    args = parser.parse_args(["--from-file", "orders.json", "--account", "Fennel:X"])
    with pytest.raises(CliRuntimeError) as excinfo:
        main.reject_unhonored_account(args)
    assert excinfo.value.exit_code == ExitCode.INVALID_ARGS
    assert "batch" in str(excinfo.value)


@pytest.mark.parametrize("action", ["buy", "sell"])
def test_buy_and_sell_accept_account_in_either_position(parser, action):
    after = parser.parse_args([action, "1", "KAPA", "--account", "Fennel:X"])
    assert after.account == ["Fennel:X"]
    main.reject_unhonored_account(after)  # must not raise

    # The trade subparser's default is SUPPRESS precisely so it does not
    # overwrite a value the root parser already parsed.
    before = parser.parse_args(["--account", "Fennel:X", action, "1", "KAPA"])
    assert before.account == ["Fennel:X"]
    main.reject_unhonored_account(before)


@pytest.mark.parametrize("action", ["buy", "sell"])
def test_omitting_account_leaves_it_unset(parser, action):
    args = parser.parse_args([action, "1", "KAPA"])
    assert getattr(args, "account", None) is None
    main.reject_unhonored_account(args)


def test_account_with_no_action_at_all_is_refused(parser):
    """The TUI path, which never goes through `run_cli`."""
    args = parser.parse_args(["--account", "Fennel:X"])
    with pytest.raises(CliRuntimeError) as excinfo:
        main.reject_unhonored_account(args)
    assert excinfo.value.exit_code == ExitCode.INVALID_ARGS
    assert "TUI" in str(excinfo.value)


def test_account_with_buy_plus_from_file_is_refused_as_batch(parser):
    """`--from-file` outranks the action in `run_cli`'s dispatch: `buy` with
    `--from-file` routes to `run_batch` and never reaches
    `run_trade`. So buy/sell are account-aware only when they execute as a
    trade — otherwise this is precisely the accepted-and-dropped batch case."""
    args = parser.parse_args(
        ["buy", "1", "KAPA", "--from-file", "orders.json", "--account", "Fennel:X"]
    )
    with pytest.raises(CliRuntimeError) as excinfo:
        main.reject_unhonored_account(args)
    assert excinfo.value.exit_code == ExitCode.INVALID_ARGS
    assert "batch" in str(excinfo.value)
