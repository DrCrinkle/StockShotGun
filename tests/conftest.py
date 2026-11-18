from __future__ import annotations

import sys
from pathlib import Path

# Put `src` on the path so top-level test modules import the same way the
# tests/agentic and tests/enforcement conftests already arrange for their dirs.
SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
# The shared FakeEngine (`engine_fake`) lives beside the tests.
TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Every order run writes the RSA ledger for a placed buy. A test that
    names no store must land in its own temp file, never the project's
    default database."""
    monkeypatch.setenv("SSG_DB_PATH", str(tmp_path / "automation.sqlite3"))


@pytest.fixture(autouse=True)
def _no_live_finra(monkeypatch: pytest.MonkeyPatch) -> None:
    """The signals scan always includes the FINRA source. Tests that don't
    inject a FINRA fetcher must never reach api.finra.org, so the real fetch
    fails loudly instead. Sources fail independently, so a Nasdaq-only test
    still sees its own signals."""
    from rsa_domain.signals import finra

    async def _blocked(*args, **kwargs):
        raise RuntimeError("live FINRA fetch disabled in tests")

    monkeypatch.setattr(finra, "fetch_daily_list", _blocked)


@pytest.fixture(autouse=True)
def _no_live_edgar(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same guard for SEC EDGAR: no test may reach efts.sec.gov or sec.gov
    unless it explicitly restores the real functions (test_signals_edgar)."""
    from rsa_domain.signals import edgar

    async def _blocked(*args, **kwargs):
        raise RuntimeError("live EDGAR fetch disabled in tests")

    monkeypatch.setattr(edgar, "fetch_split_filings", _blocked)
    monkeypatch.setattr(edgar, "resolve_cik", _blocked)
