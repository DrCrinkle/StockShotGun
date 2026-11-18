"""The post-split sweep: read what each broker holds of a ticker once, then
classify it per account (an ad-hoc sweep) or per ledger position (a trade
sweep). Both the `sweep` CLI and the engine's `run_sweep` tool use this."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum
from typing import Any

from brokers import holdings as holdings_reader
from brokers.errors import BrokerLoginFailed
from rsa_domain.ratio import SplitRatio


class HoldingsOutcome(StrEnum):
    SUCCESS = "success"
    NO_CREDENTIALS = "no_creds"
    AUTH_FAILURE = "auth_fail"
    QUERY_ERROR = "query_error"


class SweepStatus(StrEnum):
    AWAITING_SPLIT = "awaiting_split"
    PROCESSING = "processing"
    FRACTIONAL_PENDING = "fractional_pending"
    SHARE_ARRIVED = "share_arrived"
    AMBIGUOUS = "ambiguous"
    SKIPPED = "skipped"
    ERROR = "error"


@dataclass(frozen=True)
class BrokerSplitProfile:
    clearing: str
    processing_window_days: int
    fractional_intermediate: bool
    round_up_expected: bool
    trade_may_be_blocked: bool
    cil_likely: bool
    notes: str


UNKNOWN_PROFILE = BrokerSplitProfile(
    "unknown", 20, False, False, False, False, "No split profile configured"
)

# RSA tuning per broker, keyed by registry name (a test holds the key set to
# `brokers.registry.enabled_names()`). Clearing tiers are described in
# plugin/skills/rsa-operator/references/broker-settlement.md.
BROKER_PROFILES: dict[str, BrokerSplitProfile] = {
    "Robinhood": BrokerSplitProfile(
        "self",
        15,
        True,
        True,
        True,
        False,
        "Delivers fractional first, rounds up later",
    ),
    "TastyTrade": BrokerSplitProfile(
        "self",
        15,
        True,
        True,
        False,
        False,
        "Fractional may be permanently unsellable",
    ),
    "BBAE": BrokerSplitProfile(
        "apex", 25, False, True, False, False, "$0.25 round-up fee"
    ),
    "Firstrade": BrokerSplitProfile(
        "apex", 25, False, True, False, False, "Follows issuer instructions"
    ),
    "Public": BrokerSplitProfile(
        "apex", 25, False, True, False, False, "Reverse split fee applies"
    ),
    "SoFi": BrokerSplitProfile(
        "apex", 25, False, True, False, False, "Shows PRESPLIT activity"
    ),
    "Webull": BrokerSplitProfile(
        "apex", 25, False, True, False, False, "Omnibus with Apex, not self-clearing"
    ),
    "Schwab": BrokerSplitProfile(
        "self", 5, False, False, False, True, "CIL only - does not round up"
    ),
    "WellsFargo": BrokerSplitProfile(
        "self", 10, False, True, False, False, "Cannot buy OTC under $1"
    ),
    "Chase": BrokerSplitProfile(
        "self", 10, False, False, False, True, "$5 OTC restriction, low RSA priority"
    ),
    "Fennel": BrokerSplitProfile(
        "unknown",
        20,
        False,
        True,
        True,
        False,
        "Blocks trading until share arrives",
    ),
    "Tradier": BrokerSplitProfile(
        "rqd", 20, False, False, False, False, "$0.75 reorg fee"
    ),
    # Not characterised yet: broker-settlement.md has no tier for it.
    "Fidelity": UNKNOWN_PROFILE,
}



def profile_for(broker: str) -> BrokerSplitProfile:
    return BROKER_PROFILES.get(broker, UNKNOWN_PROFILE)


# A position recorded under one of these ids belongs to a broker that fans an
# order out across its accounts itself, so its holding is every account's.
# "primary" is the execution layer's placeholder for "no account chosen".
BLIND_ACCOUNT_IDS = frozenset({"", "primary"})


def is_blind_account(account_id: str | None) -> bool:
    return (account_id or "").strip().lower() in BLIND_ACCOUNT_IDS


# Reads one broker's holdings of one symbol: `{account_id: [position, ...]}`,
# None when the broker has no session (not configured), raising when the read
# failed and `BrokerNotRegistered` when the surface runs no such broker. The
# CLI passes the registry's holdings functions, the engine its broker servers.
HoldingsReader = Callable[[str, str], Awaitable[Any]]


class BrokerNotRegistered(LookupError):
    """The reader has no broker by that name: nothing was tried, so this is
    not a failed read. A sweep still reports the position as an error."""

    def __init__(self) -> None:
        super().__init__("broker_not_registered")


@dataclass(frozen=True)
class BrokerReading:
    """What one broker holds of a ticker, read once per sweep."""

    broker: str
    outcome: HoldingsOutcome
    held: dict[str, float]  # account -> shares, only accounts holding any
    symbol: str  # the ticker, or `{ticker}D` when shares sit under the temporary symbol
    message: str  # why nothing was read, or a note about the read; "" otherwise


@dataclass
class SweepResult:
    broker: str
    account_id: str
    holdings_outcome: HoldingsOutcome
    status: SweepStatus
    observed_qty: float | None
    expected_post_qty: int
    pre_split_qty: int
    profile: BrokerSplitProfile
    details: str
    # The status before the expected split date was used to settle AMBIGUOUS.
    initial_status: SweepStatus
    symbol: str
    error: str | None = None  # set when the holdings read failed
    position_id: int | None = None  # set when sweeping a ledger trade


def classify_holding(
    observed_qty: float | None, pre_split_qty: int, expected_post_qty: int
) -> SweepStatus:
    if observed_qty is None or observed_qty == 0:
        return SweepStatus.PROCESSING
    if observed_qty == pre_split_qty and pre_split_qty == expected_post_qty:
        return SweepStatus.AMBIGUOUS
    if observed_qty == pre_split_qty and pre_split_qty != expected_post_qty:
        return SweepStatus.AWAITING_SPLIT
    if 0 < observed_qty < 1:
        return SweepStatus.FRACTIONAL_PENDING
    if (
        observed_qty >= 1
        and observed_qty <= expected_post_qty
        and observed_qty < pre_split_qty
    ):
        return SweepStatus.SHARE_ARRIVED
    return SweepStatus.PROCESSING


def status_summary(results: list[SweepResult]) -> dict[str, int]:
    summary = {
        "total_brokers_checked": len({result.broker for result in results}),
        "share_arrived": 0,
        "processing": 0,
        "fractional_pending": 0,
        "awaiting_split": 0,
        "ambiguous": 0,
        "skipped": 0,
        "error": 0,
    }
    for result in results:
        summary[result.status.value] += 1
    return summary


def resolve_ambiguous_with_date(
    status: SweepStatus,
    expected_split_date: str | None,
    processing_window_days: int,
    today: date,
) -> SweepStatus:
    if status != SweepStatus.AMBIGUOUS:
        return status
    if expected_split_date is None:
        return SweepStatus.AMBIGUOUS
    split_date = date.fromisoformat(expected_split_date)
    if today > split_date + timedelta(days=processing_window_days):
        return SweepStatus.SHARE_ARRIVED
    return SweepStatus.AMBIGUOUS


# --- reading --------------------------------------------------------------


async def read_brokers(
    brokers: list[str], ticker: str, read_holdings: HoldingsReader
) -> list[BrokerReading]:
    """Read every broker concurrently, in the order given."""
    return list(
        await asyncio.gather(
            *(_read_broker(broker, ticker, read_holdings) for broker in brokers)
        )
    )


async def _read_broker(
    broker: str, ticker: str, read_holdings: HoldingsReader
) -> BrokerReading:
    try:
        holdings = await read_holdings(broker, ticker)
    except Exception as exc:  # noqa: BLE001 — one broker failing must not sink the sweep
        return BrokerReading(broker, _failure_outcome(exc), {}, ticker, str(exc))
    if holdings is None:
        return BrokerReading(
            broker,
            HoldingsOutcome.NO_CREDENTIALS,
            {},
            ticker,
            "No credentials configured or no broker session available",
        )

    held = holdings_reader.quantity_by_account(holdings, ticker)
    if held:
        return BrokerReading(broker, HoldingsOutcome.SUCCESS, held, ticker, "")

    # During reorganisation the post-split shares can trade under a temporary
    # symbol with a D suffix (e.g. AREBD) for a few weeks.
    suffixed = f"{ticker}D"
    try:
        suffixed_holdings = await read_holdings(broker, suffixed)
    except Exception as exc:  # noqa: BLE001 — the primary read succeeded; keep it
        return BrokerReading(
            broker,
            HoldingsOutcome.SUCCESS,
            {},
            ticker,
            f"No primary position found; {suffixed} query failed: {exc}",
        )
    held = holdings_reader.quantity_by_account(suffixed_holdings, suffixed)
    if held:
        return BrokerReading(
            broker,
            HoldingsOutcome.SUCCESS,
            held,
            suffixed,
            f"Found under temporary symbol {suffixed}",
        )
    return BrokerReading(broker, HoldingsOutcome.SUCCESS, {}, ticker, "")


def _failure_outcome(exc: Exception) -> HoldingsOutcome:
    if isinstance(exc, BrokerLoginFailed):
        return HoldingsOutcome.AUTH_FAILURE
    message = str(exc).lower()
    auth_markers = ("auth", "login", "credential", "unauthorized", "forbidden")
    if any(marker in message for marker in auth_markers):
        return HoldingsOutcome.AUTH_FAILURE
    return HoldingsOutcome.QUERY_ERROR


# --- classifying ----------------------------------------------------------


def results_by_account(
    reading: BrokerReading, pre_split_qty: int, ratio: SplitRatio
) -> list[SweepResult]:
    """One result per account holding the ticker, or one broker-wide result
    (account "---") when nothing is held or nothing could be read. Used when
    there is no ledger trade, so no account list to compare against."""
    accounts: dict[str, float | None] = dict(reading.held)
    if not accounts:
        accounts = {"---": 0.0 if reading.outcome == HoldingsOutcome.SUCCESS else None}
    return [
        _result(reading, account, observed, pre_split_qty, ratio, None, None, None)
        for account, observed in accounts.items()
    ]


def result_for_position(
    reading: BrokerReading,
    position_id: int,
    account_id: str,
    pre_split_qty: int,
    ratio: SplitRatio,
    expected_split_date: str | None,
    today: date,
) -> SweepResult:
    """A ledger position's result: its own account's shares, or every
    account's for a blind position. AMBIGUOUS is settled by the expected
    split date once the broker's processing window has passed."""
    observed: float | None = None
    if reading.outcome == HoldingsOutcome.SUCCESS:
        observed = (
            sum(reading.held.values())
            if is_blind_account(account_id)
            else reading.held.get(account_id, 0.0)
        )
    return _result(
        reading,
        account_id,
        observed,
        pre_split_qty,
        ratio,
        position_id,
        expected_split_date,
        today,
    )


def _result(
    reading: BrokerReading,
    account_id: str,
    observed: float | None,
    pre_split_qty: int,
    ratio: SplitRatio,
    position_id: int | None,
    expected_split_date: str | None,
    today: date | None,
) -> SweepResult:
    profile = profile_for(reading.broker)
    expected_post_qty = ratio.post_split_qty(pre_split_qty)
    error = None
    if reading.outcome == HoldingsOutcome.NO_CREDENTIALS:
        initial = SweepStatus.SKIPPED
    elif reading.outcome != HoldingsOutcome.SUCCESS:
        initial = SweepStatus.ERROR
        error = reading.message
    else:
        initial = classify_holding(observed, pre_split_qty, expected_post_qty)
    status = (
        initial
        if today is None
        else resolve_ambiguous_with_date(
            initial, expected_split_date, profile.processing_window_days, today
        )
    )
    return SweepResult(
        broker=reading.broker,
        account_id=account_id,
        holdings_outcome=reading.outcome,
        status=status,
        observed_qty=observed,
        expected_post_qty=expected_post_qty,
        pre_split_qty=pre_split_qty,
        profile=profile,
        details=_details(reading, status, profile),
        initial_status=initial,
        symbol=reading.symbol,
        error=error,
        position_id=position_id,
    )


def _details(
    reading: BrokerReading, status: SweepStatus, profile: BrokerSplitProfile
) -> str:
    if reading.outcome != HoldingsOutcome.SUCCESS:
        return reading.message
    detail = _details_for_status(status, profile)
    return f"{reading.message}; {detail}" if reading.message else detail


def _details_for_status(status: SweepStatus, profile: BrokerSplitProfile) -> str:
    if status == SweepStatus.SHARE_ARRIVED:
        if profile.trade_may_be_blocked:
            return "Share arrived; broker may block trading until processing completes"
        return "Share arrived; ready to sell manually"
    if status == SweepStatus.FRACTIONAL_PENDING:
        return "Fractional share delivered; waiting for round-up"
    if status == SweepStatus.AWAITING_SPLIT:
        return "Pre-split quantity still visible"
    if status == SweepStatus.AMBIGUOUS:
        return "Cannot distinguish pre-split from post-split quantity; use --force"
    if status == SweepStatus.PROCESSING:
        if profile.clearing == "apex":
            return "Processing; Apex-cleared brokers may take 3+ weeks"
        if profile.cil_likely:
            return "Processing; broker may pay cash-in-lieu"
        return "Processing; post-split share not visible yet"
    return profile.notes
