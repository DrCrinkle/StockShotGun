from __future__ import annotations

import asyncio
import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from brokers import registry  # noqa: E402
from rsa_domain.ratio import parse_ratio  # noqa: E402
from rsa_domain.recap import BROKER_ALIAS_MAP  # noqa: E402
from rsa_domain.service import sweep_ticker  # noqa: E402
from rsa_domain.sweep import (  # noqa: E402
    BROKER_PROFILES,
    HoldingsOutcome,
    SweepStatus,
    classify_holding,
    resolve_ambiguous_with_date,
)


class SweepLogicTests(unittest.TestCase):
    def test_classify_quantity_states(self) -> None:
        self.assertEqual(classify_holding(None, 1, 1), SweepStatus.PROCESSING)
        self.assertEqual(classify_holding(0, 1, 1), SweepStatus.PROCESSING)
        self.assertEqual(
            classify_holding(0.04, 1, 1), SweepStatus.FRACTIONAL_PENDING
        )
        self.assertEqual(classify_holding(3, 3, 1), SweepStatus.AWAITING_SPLIT)
        self.assertEqual(classify_holding(1, 1, 1), SweepStatus.AMBIGUOUS)
        self.assertEqual(classify_holding(1, 3, 1), SweepStatus.SHARE_ARRIVED)

    def test_every_registry_broker_has_a_profile_and_no_other_name_does(self) -> None:
        # A broker added to the registry without a profile used to fall to
        # UNKNOWN_PROFILE silently (Fidelity did), and a renamed broker would
        # keep a dead key. The registry is the source of names (ADR 0004).
        self.assertEqual(set(BROKER_PROFILES), set(registry.enabled_names()))

    def test_recap_broker_aliases_name_registry_brokers(self) -> None:
        # The recap's "stocks back" lines name brokers by nickname; each alias
        # must resolve to a registry name, and every broker must be reachable.
        self.assertEqual(set(BROKER_ALIAS_MAP.values()), set(registry.enabled_names()))


def _sweep(holdings_fn, broker="Fennel", pre_qty=3, brokers=None):
    async def read(_broker: str, symbol: str):
        return await holdings_fn(symbol)

    return asyncio.run(
        sweep_ticker("AREB", parse_ratio("1:25"), pre_qty, brokers or [broker], read)
    )


class SweepTickerTests(unittest.TestCase):
    def test_distinguishes_no_credentials(self) -> None:
        async def holdings_fn(_ticker: str):
            return None

        results = _sweep(holdings_fn, broker="Tradier", pre_qty=1)
        self.assertEqual(results[0].holdings_outcome, HoldingsOutcome.NO_CREDENTIALS)
        self.assertEqual(results[0].status, SweepStatus.SKIPPED)

    def test_uses_d_suffix_fallback(self) -> None:
        async def holdings_fn(ticker: str):
            if ticker == "AREBD":
                return {"acct": [{"symbol": "AREBD", "quantity": 1}]}
            return {}

        [result] = _sweep(holdings_fn)
        self.assertEqual(result.status, SweepStatus.SHARE_ARRIVED)
        self.assertEqual(result.symbol, "AREBD")
        self.assertIn("AREBD", result.details)

    def test_a_failed_read_is_an_error_with_its_message(self) -> None:
        async def holdings_fn(_ticker: str):
            raise RuntimeError("HTTP 500")

        [result] = _sweep(holdings_fn)
        self.assertEqual(result.status, SweepStatus.ERROR)
        self.assertEqual(result.holdings_outcome, HoldingsOutcome.QUERY_ERROR)
        self.assertEqual(result.error, "HTTP 500")
        self.assertEqual(result.details, "HTTP 500")  # no stray traceback text

    def test_only_the_swept_symbol_counts(self) -> None:
        async def holdings_fn(ticker: str):
            return {"acct": [{"symbol": "AREB", "quantity": 1}, {"symbol": "XYZ", "quantity": 50}]}

        [result] = _sweep(holdings_fn)
        self.assertEqual(result.observed_qty, 1.0)

    def test_each_result_belongs_to_the_broker_that_produced_it(self) -> None:
        # The old fan-out zipped results against the unfiltered broker list,
        # so one broker's error could be reported under another's name.
        async def read(broker: str, symbol: str):
            if broker == "Public":
                raise RuntimeError("public down")
            return {f"{broker}-acct": [{"symbol": symbol, "quantity": 1}]}

        results = asyncio.run(
            sweep_ticker("AREB", parse_ratio("1:25"), 3, ["Fennel", "Public", "Webull"], read)
        )
        by_broker = {r.broker: r for r in results}
        self.assertEqual(by_broker["Public"].status, SweepStatus.ERROR)
        self.assertEqual(by_broker["Fennel"].account_id, "Fennel-acct")
        self.assertEqual(by_broker["Webull"].account_id, "Webull-acct")


class ResolveAmbiguousWithDateTests(unittest.TestCase):
    def test_passes_through_non_ambiguous_status(self) -> None:
        result = resolve_ambiguous_with_date(
            SweepStatus.PROCESSING,
            expected_split_date="2026-04-01",
            processing_window_days=10,
            today=date(2026, 5, 1),
        )
        self.assertEqual(result, SweepStatus.PROCESSING)

    def test_returns_ambiguous_when_no_expected_date(self) -> None:
        result = resolve_ambiguous_with_date(
            SweepStatus.AMBIGUOUS,
            expected_split_date=None,
            processing_window_days=10,
            today=date(2026, 5, 1),
        )
        self.assertEqual(result, SweepStatus.AMBIGUOUS)

    def test_resolves_to_share_arrived_after_window(self) -> None:
        result = resolve_ambiguous_with_date(
            SweepStatus.AMBIGUOUS,
            expected_split_date="2026-04-01",
            processing_window_days=10,
            today=date(2026, 4, 12),
        )
        self.assertEqual(result, SweepStatus.SHARE_ARRIVED)

    def test_stays_ambiguous_at_window_boundary(self) -> None:
        result = resolve_ambiguous_with_date(
            SweepStatus.AMBIGUOUS,
            expected_split_date="2026-04-01",
            processing_window_days=10,
            today=date(2026, 4, 11),
        )
        self.assertEqual(result, SweepStatus.AMBIGUOUS)

    def test_stays_ambiguous_inside_window(self) -> None:
        result = resolve_ambiguous_with_date(
            SweepStatus.AMBIGUOUS,
            expected_split_date="2026-04-01",
            processing_window_days=10,
            today=date(2026, 4, 5),
        )
        self.assertEqual(result, SweepStatus.AMBIGUOUS)


if __name__ == "__main__":
    unittest.main()
