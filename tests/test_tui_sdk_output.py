"""The TUI sends broker SDK output into its panel without importing any SDK.

Each SDK's redirect is its broker's `BrokerSpec.redirect_output` hook.
"""

from __future__ import annotations

import importlib.abc
import importlib.machinery
import io
import re
import sys
from pathlib import Path

import robin_stocks.robinhood as rh

from brokers import registry
from tui.app import redirect_broker_sdk_outputs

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

    restores = redirect_broker_sdk_outputs(panel)
    try:
        assert rh.get_output() is panel
    finally:
        for restore in restores:
            restore()

    assert rh.get_output() is before
    assert [s.name for s in registry.all_specs() if s.redirect_output] == ["Robinhood"]


class _RaisesAtImport(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Imports `module` by raising, as an SDK that fails at import would."""

    def __init__(self, module: str) -> None:
        self.module = module

    def find_spec(self, name, path, target=None):
        return importlib.machinery.ModuleSpec(name, self) if name == self.module else None

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        raise RuntimeError("SDK raised at import")


def test_a_broker_whose_module_raises_at_import_is_left_out_not_fatal(monkeypatch):
    """Any exception at import, not only `ImportError`, leaves the broker out, as
    `load_broker` decides for the engine; otherwise TUI start crashes."""
    monkeypatch.setattr(registry, "_resolve_cache", {})
    monkeypatch.setattr(registry, "_call_cache", {})
    monkeypatch.delitem(sys.modules, "brokers.robinhood", raising=False)
    monkeypatch.setattr(sys, "meta_path", [_RaisesAtImport("brokers.robinhood"), *sys.meta_path])

    assert redirect_broker_sdk_outputs(io.StringIO()) == []
