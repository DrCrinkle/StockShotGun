"""The TUI sends broker SDK output into its panel without importing any SDK.

It used to import robin_stocks itself to redirect Robinhood's output stream.
That knowledge is now a `BrokerSpec.redirect_output` hook the TUI calls for
every broker that has one.
"""

from __future__ import annotations

import io
import re
from pathlib import Path

import robin_stocks.robinhood as rh

from brokers import registry
from tui.app import _redirect_broker_sdk_outputs

ROOT = Path(__file__).resolve().parents[1]
SDK_MODULES = ("robin_stocks", "tastytrade", "firstrade", "schwab", "bbae_invest_api",
               "zendriver", "curl_cffi")


def test_the_tui_imports_no_broker_sdk():
    pattern = re.compile(rf"^\s*(?:from|import)\s+({'|'.join(SDK_MODULES)})\b", re.MULTILINE)
    offenders = [
        f"{path.name}: {m.group(0).strip()}"
        for path in sorted((ROOT / "src" / "tui").glob("*.py"))
        for m in pattern.finditer(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []


def test_robinhood_output_goes_to_the_panel_and_comes_back():
    before = rh.get_output()
    panel = io.StringIO()

    restores = _redirect_broker_sdk_outputs(panel)
    try:
        assert rh.get_output() is panel
    finally:
        for restore in restores:
            restore()

    assert rh.get_output() is before
    assert [s.name for s in registry.all_specs() if s.redirect_output] == ["Robinhood"]
