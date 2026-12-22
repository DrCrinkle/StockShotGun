"""A flag only some commands read is declared by those commands alone.

`--recap-file`, `--today-mmdd`, `--default-qty`, `--split-ratio` and
`--db-path` used to sit on a parent every subcommand inherited, so
`holdings --recap-file x` parsed and was silently dropped. `--db-path` and
`--split-ratio` also stay on the root parser, for the batch path
(`--from-file` takes no subcommand).
"""

from __future__ import annotations

import pytest

import main
from cli_runtime import ExitCode

# (flag, value, the commands that read it, with the positionals each needs)
SCOPED: list[tuple[str, str, dict[str, list[str]]]] = [
    ("--force-reconcile", "split-confirmed", {"buy": ["1", "KAPA", "5"]}),
    ("--recap-file", "r.txt", {"automate": []}),
    ("--today-mmdd", "08/28", {"automate": []}),
    ("--default-qty", "2", {"automate": []}),
    ("--split-ratio", "1:10", {"buy": ["1", "KAPA"], "sell": ["1", "KAPA"]}),
    (
        "--db-path",
        "/tmp/s.sqlite3",
        {
            "buy": ["1", "KAPA"],
            "sell": ["1", "KAPA"],
            "automate": [],
            "sweep": ["KAPA"],
            "signals": ["list"],
            "status": [],
        },
    ),
]

POSITIONALS = {
    "buy": ["1", "KAPA"],
    "sell": ["1", "KAPA"],
    "setup": [],
    "webull-token": [],
    "fidelity-login": [],
    "holdings": ["KAPA"],
    "health": [],
    "automate": [],
    "sweep": ["KAPA"],
    "signals": ["list"],
    "status": [],
}


def test_the_table_names_every_command():
    assert set(POSITIONALS) == set(main.COMMANDS)


@pytest.mark.parametrize(
    "flag,value,command,positionals",
    [
        (flag, value, command, positionals)
        for flag, value, readers in SCOPED
        for command, positionals in readers.items()
    ],
)
def test_a_command_that_reads_a_flag_accepts_it(flag, value, command, positionals):
    args = main.build_parser().parse_args([command, *positionals, flag, value])
    assert str(getattr(args, flag.lstrip("-").replace("-", "_"))) == value


@pytest.mark.parametrize(
    "flag,value,command,positionals",
    [
        (flag, value, command, positionals)
        for flag, value, readers in SCOPED
        for command, positionals in POSITIONALS.items()
        if command not in readers
    ],
)
def test_a_command_that_ignores_a_flag_rejects_it(flag, value, command, positionals):
    with pytest.raises(SystemExit) as excinfo:
        main.build_parser().parse_args([command, *positionals, flag, value])
    assert excinfo.value.code == int(ExitCode.INVALID_ARGS)


@pytest.mark.parametrize("flag,value", [("--db-path", "/tmp/s.sqlite3"), ("--split-ratio", "1:10")])
def test_batch_flags_still_parse_without_a_subcommand(flag, value):
    args = main.build_parser().parse_args(["--from-file", "orders.json", flag, value])
    assert getattr(args, flag.lstrip("-").replace("-", "_")) == value


def test_a_root_db_path_survives_the_subcommand():
    """A subcommand's copy defaults to SUPPRESS, so it cannot overwrite it."""
    args = main.build_parser().parse_args(["--db-path", "/tmp/s.sqlite3", "status"])
    assert args.db_path == "/tmp/s.sqlite3"


def test_automate_defaults_without_its_flags():
    args = main.build_parser().parse_args(["automate"])
    assert (args.recap_file, args.today_mmdd, args.default_qty) == ("", "", 1)
