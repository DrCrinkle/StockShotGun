"""The CLI's front door: exit codes and which command a flag belongs to."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, *argv], cwd=ROOT, capture_output=True, text=True, timeout=120
    )


def test_the_launcher_returns_the_commands_exit_code():
    # It used to drop main()'s return value, so every failure exited 0.
    result = _run("stockshotgun", "--mock-brokers", "holdings")
    assert result.returncode == 2


def test_from_file_only_runs_with_buy_or_sell(tmp_path):
    batch = tmp_path / "orders.json"
    batch.write_text('{"orders": []}')
    result = _run(
        "src/main.py", "--mock-brokers", "--output", "json", "--from-file", str(batch),
        "fidelity-login",
    )
    envelope = json.loads(result.stdout)
    assert result.returncode == 2
    assert envelope["ok"] is False
    assert "--from-file" in envelope["errors"][0]["message"]


def test_importing_the_cli_resolves_no_broker_and_loads_no_tui():
    """Broker functions are resolved where an order runs, not snapshotted at
    import: `import main` must not import a broker SDK module or urwid."""
    probe = (
        "import sys; sys.path.insert(0, 'src'); import main; "
        "loaded = sorted(m for m in sys.modules if m == 'urwid' or m.startswith("
        "('brokers.robinhood', 'brokers.fennel', 'brokers.fidelity', 'robin_stocks', 'tui.app'))); "
        "print(','.join(loaded))"
    )
    result = _run("-c", probe)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""


def test_rehearsal_flags_refuse_the_tui_instead_of_placing_live_orders():
    # With no command, main opens the TUI, which places live orders; a
    # `--dry-run` or `--mock-brokers` given there used to be dropped silently.
    for flag in ("--dry-run", "--mock-brokers"):
        result = _run("src/main.py", flag)
        assert result.returncode == 2, (flag, result.stderr)
        assert f"{flag} not supported by the interactive TUI" in result.stderr


def test_a_parse_error_names_every_subcommand():
    result = _run("src/main.py", "--output", "json", "fidelity-login", "--bogus")
    assert json.loads(result.stdout)["command"] == "fidelity-login"
