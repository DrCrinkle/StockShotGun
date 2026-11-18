"""ExecutionEngine — the order-execution core every surface sits on (ADR 0006).

Imports only `execution/`, `enforcement/`, `brokers/`, `settings` and the
stdlib (plus lazy in-method imports of the RSA modules) — never `agentic/`.
"""

from __future__ import annotations

import asyncio
import settings
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from brokers import registry
from brokers.accounts import BLIND_ACCOUNT_ID
from execution.in_process import (
    AccountDiscoveryError,
    InProcessBroker,
    BrokerMCPSpec,
    ValidateFn,
    build_broker_mcp_spec,
)
from execution.ports import BrokerPort
from brokers import holdings as holdings_reader
from execution.redaction import strip_credentials
from execution.sell_plan import SweptPosition, plan_sell
from execution.telemetry import logged_tool
from enforcement import (
    AccountStatusProvider,
    BrokerAccount,
    EnforcementCore,
    GateError,
    OrderIntent,
    OrderSide,
)

if TYPE_CHECKING:
    from rsa_domain.service import EdgarFetch, RsaService, SignalSource




class PermissiveAccountStatusProvider:
    """No broker reports settled cash, day-trade counts or a reconciliation
    quantity to the gate yet, so those checks pass. Swap in a real provider per
    broker as each exposes them.
    """

    def get_settled_cash(self, broker: str, account_id: str) -> float:
        return 10_000_000.0

    def get_day_trades_in_window(self, broker: str, account_id: str) -> int:
        return 0

    def get_observed_qty(self, broker: str, account_id: str, ticker: str) -> float:
        return 0.0


class AccountTargetError(ValueError):
    """A `--account` selector named a broker or account that discovery did not.

    Raised before the intent is built, so nothing is proposed and no token is
    minted against a target that does not exist.
    """


def filter_accounts_by_selection(
    accounts_by_broker: dict[str, list[str]],
    selection: dict[str, list[str]] | None,
) -> dict[str, list[str]]:
    """Narrow discovered accounts to the operator's `--account` selection.

    An empty or absent selection returns discovery untouched — every account at
    every selected broker, which is the documented default (ADR 0007). Order
    follows discovery, not the order the operator typed, so the intent hash does
    not depend on argument order.
    """
    if not selection:
        return accounts_by_broker

    filtered: dict[str, list[str]] = {}
    for broker, discovered in accounts_by_broker.items():
        wanted = selection.get(broker)
        if wanted is None:
            filtered[broker] = discovered
            continue
        unknown = [a for a in wanted if a not in discovered]
        if unknown:
            raise AccountTargetError(
                f"--account named {', '.join(unknown)} at {broker}, which has "
                f"{', '.join(discovered) or 'no discovered accounts'}."
            )
        filtered[broker] = [a for a in discovered if a in wanted]

    unknown_brokers = [b for b in selection if b not in accounts_by_broker]
    if unknown_brokers:
        raise AccountTargetError(
            f"--account named broker(s) {', '.join(unknown_brokers)}, which are "
            f"not in this order's broker set ({', '.join(accounts_by_broker) or 'none'})."
        )
    return filtered


def reject_untargetable_brokers(
    selection: dict[str, list[str]] | None,
    account_scoped_brokers: set[str],
    known_brokers: set[str] | None = None,
) -> None:
    """Refuse `--account` for brokers whose trade fn cannot target one account.

    A blind broker places across every account at once, so there is no honest
    way to honor a per-account selection for it. Saying so by name is more use
    than letting the selector fail later against the blind placeholder.

    `known_brokers` is this order's broker set. A name outside it is not a
    blind broker — it is a broker that does not exist here (a typo, or one
    excluded from `--broker`), and calling it "migration pending" would be a
    false explanation. Those pass through to `filter_accounts_by_selection`,
    which reports them as unknown. `None` means "treat every named broker as
    known", the caller-less default the unit tests use.
    """
    if not selection:
        return
    blind = sorted(
        b
        for b in selection
        if (known_brokers is None or b in known_brokers)
        and b not in account_scoped_brokers
    )
    if blind:
        raise AccountTargetError(
            f"--account is not supported for {', '.join(blind)} yet: their trade "
            "functions place across every account at once. Omit --account for "
            "these brokers to use all of their accounts (ADR 0007, migration "
            "pending)."
        )




def load_all_broker_specs() -> dict[str, BrokerMCPSpec]:
    """Build a runtime ``BrokerMCPSpec`` for every enabled broker in the registry.

    Building a spec resolves the broker's function refs (importing that broker
    module). It happens here, not at module-load, so a single broker SDK import
    failure doesn't bring down the whole engine — failing brokers are skipped
    and simply don't appear in the fan-out / `list_brokers` health output.
    """
    specs: dict[str, BrokerMCPSpec] = {}
    for spec in registry.enabled_specs():
        try:
            specs[spec.name] = build_broker_mcp_spec(spec)
        except Exception:  # noqa: BLE001 — keep the engine functional on partial failures
            continue
    return specs


@dataclass
class ExecutionEngine:
    """In-process engine holding one `InProcessBroker` per enabled broker."""

    broker_servers: dict[str, BrokerPort]
    core: EnforcementCore
    provider: AccountStatusProvider
    store_path: str = field(default_factory=settings.store_path)
    # None = the real calendars (`rsa_domain.service.default_signal_sources`).
    signal_sources: list["SignalSource"] | None = None
    # None = search SEC EDGAR full-text search.
    edgar_fetcher: "EdgarFetch | None" = None
    # Each broker's pre-flight check (`validate_targets`); a broker without
    # one passes pre-flight.
    validators: dict[str, ValidateFn] = field(default_factory=dict)

    @classmethod
    def from_all_brokers(
        cls,
        core: EnforcementCore | None = None,
        provider: AccountStatusProvider | None = None,
    ) -> "ExecutionEngine":
        specs = load_all_broker_specs()
        c = core or EnforcementCore.from_default_paths()
        servers = {name: InProcessBroker(spec, core=c) for name, spec in specs.items()}
        return cls(
            broker_servers=servers,
            core=c,
            provider=provider or PermissiveAccountStatusProvider(),
            validators={
                name: spec.validate_fn
                for name, spec in specs.items()
                if spec.validate_fn is not None
            },
        )

    def _resolve_brokers(self, brokers: list[str] | str | None) -> list[str]:
        if brokers is None or brokers == "all" or brokers == ["all"]:
            return list(self.broker_servers.keys())
        if isinstance(brokers, str):
            brokers = [brokers]
        unknown = [b for b in brokers if b not in self.broker_servers]
        if unknown:
            raise GateError(f"unknown broker(s): {unknown}")
        return brokers

    def _rsa(self) -> "RsaService":
        """The RSA service every RSA/signal tool delegates to. Imported here,
        not at module load, so importing the engine does not import
        `rsa_domain` (and the signal sources' HTTP clients) until an RSA tool
        is called."""
        from rsa_domain.service import RsaService  # type: ignore[import-untyped]

        return RsaService(self.store_path)

    @logged_tool(tool="router.get_rsa_trade")
    async def get_rsa_trade(self, trade_id: int) -> dict[str, Any]:
        """Return the rsa_trades row + all rsa_positions rows + current
        sweep_state per position. The agent reads this to know what to
        sweep / sell against. Read-only, no enforcement gate needed."""
        trade = self._rsa().trade(trade_id)
        if trade is None:
            return {"ok": False, "reason": "trade_not_found", "trade_id": trade_id}
        return {
            "ok": True,
            "trade_id": trade.id,
            "ticker": trade.ticker,
            "split_ratio": trade.split_ratio,
            "expected_split_date": trade.expected_split_date,
            "notes": trade.notes,
            "created_at": trade.created_at,
            "positions": [
                {
                    "position_id": p.id,
                    "broker": p.broker,
                    "account_id": p.account_id,
                    "pre_split_qty": p.pre_split_qty,
                    "sweep_status": p.status,
                    "observed_qty": p.observed_qty,
                    "expected_post_qty": p.expected_post_qty,
                    "last_checked": p.last_checked,
                    "sold_at": p.sold_at,
                }
                for p in trade.positions
            ],
        }

    @logged_tool(tool="router.run_sweep")
    async def run_sweep(
        self,
        trade_id: int,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """Classify every position in an RSA trade against current broker
        holdings (`RsaService.sweep_trade`, the same sweep `sweep
        --from-trade` runs). Surfaces per-position status (`share_arrived`,
        `processing`, `awaiting_split`, `skipped`, `error`, ...) so the agent
        can decide which positions are ready to sell; `sell_arrived` proposes
        those sells. `dry_run=False` also records each observation.

        Per-broker `processing_window_days` from `BROKER_PROFILES` resolves
        AMBIGUOUS classifications once `expected_split_date` + window has
        elapsed. `symbol` is where the shares were seen: the ticker, or its
        temporary `{ticker}D` symbol during reorganisation.
        """
        return await self._sweep(trade_id, self.read_holdings, dry_run=dry_run)

    async def _sweep(
        self, trade_id: int, read_holdings: Any, *, dry_run: bool
    ) -> dict[str, Any]:
        from rsa_domain.service import InvalidSplitRatio  # type: ignore[import-untyped]

        today = date.today()
        try:
            sweep = await self._rsa().sweep_trade(
                trade_id,
                read_holdings,
                today=today,
                now=datetime.now(),
                persist=not dry_run,
            )
        except LookupError:
            return {"ok": False, "reason": "trade_not_found", "trade_id": trade_id}
        except InvalidSplitRatio as e:
            return {
                "ok": False,
                "reason": "invalid_split_ratio",
                "detail": str(e),
                "trade_id": trade_id,
            }

        from rsa_domain.sweep import status_summary  # type: ignore[import-untyped]

        classifications = [
            {
                "position_id": r.position_id,
                "broker": r.broker,
                "account_id": r.account_id,
                "pre_split_qty": r.pre_split_qty,
                "expected_post_qty": r.expected_post_qty,
                "observed_qty": r.observed_qty,
                "symbol": r.symbol,
                "initial_status": r.initial_status.value,
                "resolved_status": r.status.value,
                "processing_window_days": r.profile.processing_window_days,
                "error": r.error,
            }
            for r in sweep.results
        ]
        return {
            "ok": True,
            "trade_id": trade_id,
            "ticker": sweep.trade.ticker,
            "split_ratio": sweep.trade.split_ratio,
            "expected_split_date": sweep.trade.expected_split_date,
            "today": today.isoformat(),
            "dry_run": dry_run,
            "classifications": classifications,
            "summary": status_summary(sweep.results),
            "would_sell": [
                c for c in classifications if c["resolved_status"] == "share_arrived"
            ],
            "persisted_position_ids": sweep.persisted_position_ids,
        }

    async def read_holdings(self, broker: str, symbol: str) -> Any:
        """The RSA service's holdings reader over this engine's broker servers."""
        from rsa_domain.sweep import BrokerNotRegistered  # type: ignore[import-untyped]

        server = self.broker_servers.get(broker)
        if server is None:
            raise BrokerNotRegistered()
        return await server.get_holdings_at_broker(symbol)

    @logged_tool(tool="router.recap_ingest")
    async def recap_ingest(self, recap_text: str) -> dict[str, Any]:
        """Parse a chat recap and persist all four signal tiers
        (`RsaService.ingest_recap`, the same path `automate` uses).

        Returns the per-tier counts plus the categorized lists so the agent
        can act on each tier without a second call. The actionable buy
        signals (UPCOMING BUYS) flow through `get_due_buy_signals` into the
        automate path on its next run; research + TBA are watchlists.
        """
        result, counts = self._rsa().ingest_recap(recap_text, datetime.now())
        return {
            "ok": True,
            "counts": counts,
            "upcoming": [
                {
                    "ticker": u.ticker,
                    "date_mmdd": u.date_mmdd,
                    "ratio": u.ratio,
                    "round_num": u.round_num,
                    "notes": u.notes,
                }
                for u in result.upcoming
            ],
            "stock_back": [
                {"ticker": s.ticker, "detail": s.detail, "brokers": s.brokers}
                for s in result.stock_back
            ],
            "research": [
                {
                    "ticker": r.ticker,
                    "date_mmdd": r.date_mmdd,
                    "notes": r.notes,
                }
                for r in result.research
            ],
            "tba": [
                {"ticker": t.ticker, "ratio": t.ratio, "notes": t.notes}
                for t in result.tba
            ],
        }

    @logged_tool(tool="router.scan_signals")
    async def scan_signals(self, refresh: bool = True) -> dict[str, Any]:
        """Scan the reverse-split sources (Nasdaq calendar + FINRA OTC Daily
        List) into calendar_signals (refresh=True) or just read staged 'new'
        signals (refresh=False). Read/ingest only — never proposes or
        executes orders.

        Sources fail independently: if one fails, the others still ingest and
        the result carries `errors: {source: message}`. Only when every source
        fails does it return `{"ok": False, "error": ..., "source": ...}`
        instead of raising — a fetch failure is routine, not fatal.
        """
        from rsa_domain.service import SignalScan  # type: ignore[import-untyped]

        rsa = self._rsa()
        scan = SignalScan()
        if refresh:
            scan = await rsa.scan_signals(datetime.now(), self.signal_sources)
            if scan.all_failed:
                return {
                    "ok": False,
                    "error": scan.error_summary(),
                    "source": ",".join(scan.errors),
                    "errors": scan.errors,
                }
        result: dict[str, Any] = {
            "ok": True,
            "counts": scan.counts,
            "signals": rsa.list_signals("new"),
        }
        if scan.errors:
            result["errors"] = scan.errors
        return result

    @logged_tool(tool="router.scan_split_filings")
    async def scan_split_filings(self, lookback_days: int = 3) -> dict[str, Any]:
        """Ingest SEC filings that mention a reverse split into edgar_leads,
        then return every 'new' lead. Discovery only (ADR 0008): nothing here
        reads a filing or judges round-up. Never trades.

        Each lead carries `calendar_signal_count`; 0 means no calendar has
        picked the split up yet. A fetch failure returns
        `{"ok": False, "error": ..., "source": ...}` instead of raising.
        """
        from rsa_domain.signals.edgar import SOURCE_NAME  # type: ignore[import-untyped]

        try:
            counts, leads = await self._rsa().scan_split_filings(
                lookback_days, datetime.now(), self.edgar_fetcher
            )
        except Exception as exc:  # noqa: BLE001 — fetch failure is routine, not fatal
            return {"ok": False, "error": str(exc), "source": SOURCE_NAME}
        return {"ok": True, "counts": counts, "leads": leads}

    @logged_tool(tool="router.find_split_filings")
    async def find_split_filings(
        self, ticker: str, lookback_days: int = 365
    ) -> dict[str, Any]:
        """Live lookup of one issuer's reverse-split filings, newest first,
        each with its document URL. Read-only and unstored: it finds the
        filings the agent must read, it does not read them."""
        from rsa_domain.signals.edgar import SOURCE_NAME  # type: ignore[import-untyped]

        try:
            cik, filings = await self._rsa().find_split_filings(ticker, lookback_days)
        except Exception as exc:  # noqa: BLE001 — fetch failure is routine, not fatal
            return {"ok": False, "error": str(exc), "source": SOURCE_NAME}
        if cik is None:
            return {
                "ok": True,
                "ticker": ticker.upper(),
                "cik": None,
                "filings": [],
                "note": "ticker not in SEC company_tickers.json "
                "(common for OTC shells and ADRs); search EDGAR by company name",
            }
        return {
            "ok": True,
            "ticker": ticker.upper(),
            "cik": cik,
            "filings": [
                {
                    "accession": f.accession,
                    "form": f.form,
                    "file_date": f.file_date,
                    "items": list(f.items),
                    "url": f.url,
                }
                for f in filings
            ],
        }

    @logged_tool(tool="router.dismiss_edgar_lead")
    async def dismiss_edgar_lead(self, lead_id: int, reason: str) -> dict[str, Any]:
        """Mark a 'new' EDGAR lead dismissed with a reason (audit trail)."""
        try:
            self._rsa().dismiss_edgar_lead(lead_id, reason, datetime.now())
        except ValueError as exc:
            return {"ok": False, "lead_id": lead_id, "error": str(exc)}
        return {"ok": True, "lead_id": lead_id, "status": "dismissed"}

    @logged_tool(tool="router.dismiss_signal")
    async def dismiss_signal(self, signal_id: int, reason: str) -> dict[str, Any]:
        """Mark a 'new' calendar signal dismissed with a reason (audit trail)."""
        try:
            self._rsa().dismiss_signal(signal_id, reason, datetime.now())
        except ValueError as exc:
            return {"ok": False, "signal_id": signal_id, "error": str(exc)}
        return {"ok": True, "signal_id": signal_id, "status": "dismissed"}

    @logged_tool(tool="router.promote_signal")
    async def promote_signal(self, signal_id: int) -> dict[str, Any]:
        """Promote a calendar signal into the automate due-buy queue. The buy
        is NOT executed by this call, but it will be gated and executed on
        the next automate run — and a signal without an effective date
        becomes immediately due. Dismiss instead if unsure."""
        try:
            buy_id = self._rsa().promote_signal(signal_id, datetime.now())
        except ValueError as exc:
            return {"ok": False, "signal_id": signal_id, "error": str(exc)}
        return {"ok": True, "signal_id": signal_id, "buy_signal_id": buy_id}

    @logged_tool(tool="router.sell_arrived")
    async def sell_arrived(
        self,
        trade_id: int,
        price: float | None = None,
    ) -> dict[str, Any]:
        """One-shot: run a sweep and PROPOSE sells for every ARRIVED leg.

        Returns a `proposal_id` the agent passes to `execute_order` after
        principal review. Never auto-executes — live sells still require the
        explicit two-step propose/execute flow with `--live`.

        Proposals go through `propose_order`, the one propose path, with the
        legs named: an account-scoped broker sells each arrived position in
        its own account; a blind broker gets one blind leg, only when every
        position there arrived and every account holds the same quantity
        (`execution.sell_plan`). Each leg's quantity is the observed
        post-split quantity, and one proposal is minted per quantity. A
        position that cannot be sold safely is listed in `not_proposed`.
        The price arg, if supplied, applies to every leg; otherwise the
        proposal is a market-order-shaped intent.
        """
        # The sweep's own holdings reads, kept so a blind broker's per-account
        # quantities are known without reading it a second time.
        reads: dict[tuple[str, str], Any] = {}

        async def read_and_keep(broker: str, symbol: str) -> Any:
            reads[(broker, symbol)] = await self.read_holdings(broker, symbol)
            return reads[(broker, symbol)]

        sweep_result = await self._sweep(trade_id, read_and_keep, dry_run=True)
        if not sweep_result.get("ok"):
            return sweep_result
        arrived = sweep_result.get("would_sell", [])
        if not arrived:
            return {
                "ok": False,
                "reason": "no_arrived_positions",
                "trade_id": trade_id,
                "summary": sweep_result.get("summary"),
                "detail": "no positions classified as share_arrived; nothing to sell",
            }

        ticker = sweep_result["ticker"]
        plan = plan_sell(
            ticker,
            [
                SweptPosition(
                    broker=c["broker"],
                    account_id=c["account_id"],
                    symbol=c["symbol"],
                    arrived=c["resolved_status"] == "share_arrived",
                    observed_qty=c["observed_qty"],
                )
                for c in sweep_result["classifications"]
            ],
            {
                broker: holdings_reader.quantity_by_account(holdings, ticker)
                for (broker, symbol), holdings in reads.items()
                if symbol == ticker
            },
            lambda broker: self.broker_servers[broker].account_scoped_trade,
        )

        proposals: list[dict[str, Any]] = []
        for qty, accounts in plan.groups.items():
            legs = [
                {"broker": broker, "account_id": account_id}
                for broker, ids in accounts.items()
                for account_id in ids
            ]
            try:
                proposal = await self._propose(
                    ticker=ticker,
                    qty=qty,
                    side="sell",
                    brokers=list(accounts),
                    price=price,
                    dry_run=False,
                    accounts={
                        broker: ids
                        for broker, ids in accounts.items()
                        if self.broker_servers[broker].account_scoped_trade
                    },
                )
            except (GateError, AccountTargetError) as e:
                # One group's rejection doesn't kill siblings — surface the
                # failure inline and keep proposing the rest.
                proposals.append(
                    {
                        "ok": False,
                        "qty": qty,
                        "reason": getattr(e, "reason", "account_target"),
                        "detail": str(e),
                        "legs": legs,
                    }
                )
                continue
            proposals.append(
                {
                    "ok": True,
                    "qty": qty,
                    "proposal_id": proposal["proposal_id"],
                    "valid_until_ts": proposal["valid_until_ts"],
                    "estimated_usd": proposal["estimated_usd"],
                    "leg_count": proposal["leg_count"],
                    "legs": [
                        {"broker": broker, "account_id": account_id}
                        for broker, ids in proposal["accounts_by_broker"].items()
                        for account_id in ids
                    ],
                    "skipped_brokers": proposal["skipped_brokers"],
                }
            )

        successful_proposals = [p for p in proposals if p.get("ok")]
        result: dict[str, Any] = {
            "ok": bool(successful_proposals),
            "trade_id": trade_id,
            "ticker": ticker,
            "side": "sell",
            "price": price,
            "proposals": proposals,
            "proposal_count": len(successful_proposals),
            "total_estimated_usd": sum(
                float(p.get("estimated_usd", 0.0))
                for p in successful_proposals
            ),
            "total_legs": sum(
                int(p.get("leg_count", 0)) for p in successful_proposals
            ),
            "arrived_positions": [
                {"broker": c["broker"], "account_id": c["account_id"]}
                for c in arrived
            ],
        }
        # Added only when non-empty, so the common-case response has no extra key.
        if plan.refused:
            result["not_proposed"] = [r.as_dict() for r in plan.refused]
        return result

    @logged_tool(tool="router.record_rsa_trade")
    async def record_rsa_trade(
        self,
        *,
        ticker: str,
        split_ratio: str,
        execution: dict[str, Any],
        expected_split_date: str | None = None,
        signal_id: int | None = None,
    ) -> dict[str, Any]:
        """Persist an `rsa_trades` row + one `rsa_positions` row per leg the
        buy placed (`RsaService.record_trade`), so `run_sweep` and
        `sell_arrived` can see an agent's buy. `execution` is the dict
        `execute_order` returned.

        Returns `{"ok": True, "trade_id", "position_count"}`, plus
        `account_expansion` notes when a blind leg was split per account.
        A refusal (wrong ticker, dry run, nothing placed, bad quantity, ratio
        or date, or a re-submission of an open trade) is
        `{"ok": False, "error"}`, with the existing `trade_id` for a duplicate.
        """
        from rsa_domain.service import TradeRefused  # type: ignore[import-untyped]

        try:
            recorded = await self._rsa().record_trade(
                ticker=ticker,
                split_ratio=split_ratio,
                execution=execution,
                read_holdings=self.read_holdings,
                expected_split_date=expected_split_date,
                signal_id=signal_id,
            )
        except TradeRefused as refused:
            out: dict[str, Any] = {"ok": False, "error": str(refused)}
            if refused.trade_id is not None:
                out["trade_id"] = refused.trade_id
            return out
        result: dict[str, Any] = {
            "ok": True,
            "trade_id": recorded.trade_id,
            "position_count": recorded.position_count,
        }
        # Added only when non-empty, so the common-case response has no extra key.
        if recorded.expansion_notes:
            result["account_expansion"] = recorded.expansion_notes
        return result

    @logged_tool(tool="router.list_brokers")
    async def list_brokers(self) -> dict[str, Any]:
        """Aggregate per-broker health into a single response."""
        results = await asyncio.gather(
            *(srv.health_check() for srv in self.broker_servers.values()),
            return_exceptions=True,
        )
        items: list[dict[str, Any]] = []
        for name, res in zip(self.broker_servers.keys(), results):
            if isinstance(res, BaseException):
                items.append({"broker": name, "ok": False, "error": str(res)})
            else:
                items.append(res)
        return {"brokers": items, "count": len(items)}

    @logged_tool(tool="router.get_holdings")
    async def get_holdings(
        self,
        ticker: str | None = None,
        brokers: list[str] | str | None = None,
    ) -> dict[str, Any]:
        """Fan out `get_holdings_at_broker` across selected brokers in parallel."""
        names = self._resolve_brokers(brokers)
        results = await asyncio.gather(
            *(self.broker_servers[n].get_holdings_at_broker(ticker) for n in names),
            return_exceptions=True,
        )
        per_broker: list[dict[str, Any]] = []
        for name, res in zip(names, results):
            if isinstance(res, Exception):
                per_broker.append({"broker": name, "ok": False, "error": str(res)})
            else:
                # ISC-16: scrub credential-shaped keys from the broker SDK
                # payload before it leaves the process.
                per_broker.append(
                    {"broker": name, "ok": True, "holdings": strip_credentials(res)}
                )
        return {"ticker": ticker, "brokers": per_broker}

    @logged_tool(tool="router.validate_targets")
    async def validate_targets(
        self,
        *,
        selected_brokers: list[str],
        action: str,
        quantity: float,
        ticker: str,
        price: float | None,
        timeout: float = 15.0,
        progress_fn: Any = None,
    ) -> tuple[list[str], list[tuple[str, str]]]:
        """Run broker-SDK-level pre-flight validation concurrently, BEFORE
        proposing/gating. This is not enforcement — it's a fail-fast check
        against each broker's own validation function so bad legs are caught
        before a proposal is even minted, instead of surfacing mid-fan-out.

        Outcome per broker:

          - broker with no validate fn  -> validated (pass through)
          - validate fn -> (True, _)    -> validated
          - validate fn -> (None, _)    -> validated (no creds; the trade fn handles it)
          - validate fn -> (False, r)   -> skipped (broker, r)
          - validate fn raises          -> skipped (broker, first-line message, <=100 chars)
          - validate fn times out       -> skipped (broker, "Validation timed out")

        The validate fns are this engine's own (`validators`, resolved from the
        same specs as its broker servers). Returns (validated, skipped); both
        preserve `selected_brokers` order. `skipped` is a list of
        (broker, reason) tuples.
        """
        validated_set: set[str] = set()
        skipped_map: dict[str, str] = {}

        to_validate: dict[str, ValidateFn] = {}
        for broker in selected_brokers:
            fn = self.validators.get(broker)
            if fn is None:
                validated_set.add(broker)
            else:
                to_validate[broker] = fn

        async def _run_one(fn: Any) -> tuple[Any, str]:
            try:
                return await asyncio.wait_for(
                    fn(action, quantity, ticker, price), timeout=timeout
                )
            except asyncio.TimeoutError:
                return (False, "Validation timed out")
            except Exception as exc:  # noqa: BLE001 — any broker error means "can't validate"
                return (False, str(exc).split("\n")[0][:100])

        if to_validate:
            brokers = list(to_validate)
            results = await asyncio.gather(*(_run_one(to_validate[b]) for b in brokers))
            for broker, result in zip(brokers, results):
                verdict = result[0]
                if verdict is True or verdict is None:
                    validated_set.add(broker)
                else:
                    reason = result[1] if len(result) > 1 else "validation failed"
                    skipped_map[broker] = reason
                    if progress_fn is not None:
                        try:
                            progress_fn(f"[preflight] ⚠ {broker}: {reason}")
                        except Exception:
                            pass

        validated = [b for b in selected_brokers if b in validated_set]
        skipped = [(b, skipped_map[b]) for b in selected_brokers if b in skipped_map]
        return validated, skipped

    async def _discover_accounts(
        self, brokers: list[str]
    ) -> tuple[dict[str, list[str]], list[tuple[str, str]]]:
        """Per-broker account_ids — one `list_accounts_at_broker` call per
        broker, in parallel.

        Returns `(accounts_by_broker, discovery_skips)`. A broker that raises
        `AccountDiscoveryError` is EXCLUDED from the fan-out and reported in
        `discovery_skips` as `(broker, detail)`; its siblings are unaffected.

        That guard fires whenever a `multi_account=True` spec's session yields
        no real ids — which a merely expired token is enough to cause, because
        several session initializers swallow an auth failure into
        `sessions[key] = None` (e.g. `get_fennel_session`). Raising here would
        turn one broker's dead token into an estate-wide abort mid-buy-window,
        so the skip is per broker. It is surfaced rather than swallowed:
        `propose_order` merges `discovery_skips` into its `skipped_brokers`,
        which is what stops this being the silent degradation the guard exists
        to prevent (ADR 0007).

        Any other exception drops the broker without reporting it. That silent
        drop is a known defect, tracked separately.
        """
        async def _one(name: str) -> tuple[str, list[str]]:
            return name, await self.broker_servers[name].list_accounts_at_broker()

        results = await asyncio.gather(
            *(_one(n) for n in brokers), return_exceptions=True
        )
        out: dict[str, list[str]] = {}
        skips: list[tuple[str, str]] = []
        # `gather` preserves argument order, so the i-th result is `brokers[i]`
        # — the only way to name the broker behind a raised exception, which
        # carries no attribute for it.
        for broker_name, r in zip(brokers, results):
            if isinstance(r, AccountDiscoveryError):
                skips.append((broker_name, str(r)))
                continue
            if isinstance(r, BaseException):
                continue
            name, accounts = r
            # Order-preserving dedup: a broker session that reports the same
            # account_id twice must not produce two legs, which would be two
            # orders on the same account.
            deduped = list(dict.fromkeys(str(a) for a in accounts or []))
            out[name] = deduped if deduped else [BLIND_ACCOUNT_ID]
        return out, skips

    def _build_intent(
        self,
        *,
        ticker: str,
        side: str,
        qty: float,
        accounts_by_broker: dict[str, list[str]],
        price: float | None,
        dry_run: bool,
    ) -> OrderIntent:
        targets = tuple(
            BrokerAccount(name, account_id)
            for name, accounts in accounts_by_broker.items()
            for account_id in accounts
        )
        return OrderIntent(
            ticker=ticker,
            side=OrderSide(side),
            qty=qty,
            targets=targets,
            price=price,
            dry_run=dry_run,
        )

    @logged_tool(tool="router.propose_order")
    async def propose_order(
        self,
        *,
        ticker: str,
        qty: float,
        side: str,
        brokers: list[str] | str | None = None,
        price: float | None = None,
        dry_run: bool = True,
        accounts: dict[str, list[str]] | None = None,
    ) -> dict[str, Any]:
        """Mint a proposal for this order.

        Discovers accounts per broker (multi-account fan-out), narrows them by
        `accounts`, then runs the full enforcement pipeline (freeze list,
        circuit breaker, settled-cash filter, reconciliation, per-order and
        daily limits, audit-log emission) and returns the proposal id with its
        estimate. Each leg carries its own confirmation token bound to its
        EXACT (broker, account) target; `execute_order` looks the legs up by
        `proposal_id`.
        """
        return await self._propose(
            ticker=ticker,
            qty=qty,
            side=side,
            brokers=brokers,
            price=price,
            dry_run=dry_run,
            accounts=accounts,
        )

    async def _propose(
        self,
        *,
        ticker: str,
        qty: float,
        side: str,
        brokers: list[str] | str | None,
        price: float | None,
        dry_run: bool,
        accounts: dict[str, list[str]] | None,
    ) -> dict[str, Any]:
        """`propose_order`'s body, for `sell_arrived`, so its proposals are
        not logged as a second tool call."""
        names = self._resolve_brokers(brokers)
        accounts_by_broker, discovery_skips = await self._discover_accounts(names)
        reject_untargetable_brokers(
            accounts,
            {n for n in names if self.broker_servers[n].account_scoped_trade},
            known_brokers=set(names),
        )
        accounts_by_broker = filter_accounts_by_selection(accounts_by_broker, accounts)
        intent = self._build_intent(
            ticker=ticker,
            side=side,
            qty=qty,
            accounts_by_broker=accounts_by_broker,
            price=price,
            dry_run=dry_run,
        )
        proposal, decision = self.core.propose_order(
            intent,
            self.provider,
            ref_price=price if price is not None else 0.0,
        )
        return {
            "proposal_id": proposal.proposal_id,
            "valid_until_ts": proposal.valid_until_ts,
            "ttl_seconds": self.core.proposal_ttl_seconds,
            "estimated_usd": proposal.estimated_usd,
            "brokers": names,
            "accounts_by_broker": accounts_by_broker,
            "leg_count": proposal.leg_count,
            "ticker": intent.ticker,
            "side": intent.side.value,
            "qty": intent.qty,
            "price": intent.price,
            "dry_run": intent.dry_run,
            # Two sources, one list the operator reads: the gate's own skips
            # (insufficient settled cash, breaker open, ...) and the brokers
            # account discovery excluded. Merged here rather
            # than pushed into `decision.skipped_brokers` — that dataclass
            # belongs to `enforcement`, and discovery is an engine concern.
            "skipped_brokers": [
                {"broker": b, "account_id": a, "reason": r}
                for (b, a, r) in decision.skipped_brokers
            ]
            + [
                {
                    "broker": b,
                    "account_id": "",
                    "reason": "account_discovery_failed",
                    "detail": d,
                }
                for (b, d) in discovery_skips
            ],
        }

    @logged_tool(tool="router.execute_order")
    async def execute_order(
        self,
        *,
        proposal_id: str,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Fan out the live order using a previously minted fan-out proposal.

        Per-leg-token model:
          1. Look up the Proposal by `proposal_id` — pulls all N LegProposals.
          2. Dispatch each leg via `InProcessBroker.place_at_broker` with that
             leg's own token. The broker validates the leg token against its
             single-target intent (consumed atomically inside the gate).
          3. Per-leg failures isolate; one leg's intent_mismatch or
             token_already_used does NOT halt sibling legs.

        The agent supplies ONLY `proposal_id` and `dry_run` — ticker, qty,
        side, brokers, accounts, and the matching intent_hash are looked up
        from the master Proposal record. This makes execute idempotent on
        the agent side: the same proposal_id reliably names the same intent.
        """
        proposal = self.core.proposal_store.get_proposal(proposal_id)
        if proposal is None:
            return {
                "proposal_id": proposal_id,
                "dry_run": dry_run,
                "results": [],
                "success_count": 0,
                "failure_count": 0,
                "rejected": True,
                "reason": "proposal_not_found",
                "detail": f"no proposal with id {proposal_id}",
            }

        if not proposal.legs:
            return {
                "proposal_id": proposal_id,
                "dry_run": dry_run,
                "results": [],
                "success_count": 0,
                "failure_count": 0,
                "rejected": True,
                "reason": "empty_proposal",
                "detail": "proposal has no legs",
            }

        # The Proposal is self-describing (ADR 0005): it carries the order
        # params it authorizes, so execute is sufficient from the durable store
        # alone — no engine-side intent cache, works across restarts and across
        # processes. The per-leg intent_hash remains the security authority.
        ticker = proposal.ticker
        qty = proposal.qty
        side = proposal.side.value
        price = proposal.price

        # dry_run is bound into each leg's intent_hash, so a proposal is born
        # live-or-dry. Enforce that the caller's dry_run matches what was minted
        # rather than silently flipping the order's mode (or failing every leg
        # with an opaque intent_mismatch).
        if dry_run != proposal.dry_run:
            return {
                "proposal_id": proposal_id,
                "dry_run": dry_run,
                "results": [],
                "success_count": 0,
                "failure_count": 0,
                "rejected": True,
                "reason": "dry_run_mismatch",
                "detail": (
                    f"proposal minted with dry_run={proposal.dry_run}; "
                    f"execute called with dry_run={dry_run}"
                ),
            }

        async def _place_leg(leg: Any) -> Any:
            # A proposal can outlive the broker set that minted it (broker
            # SDK import failure on restart). A missing
            # broker server is a per-leg failure, not a raw KeyError that
            # aborts the whole fan-out.
            server = self.broker_servers.get(leg.broker)
            if server is None:
                return {
                    "broker": leg.broker,
                    "account_id": leg.account_id,
                    "ok": False,
                    "dry_run": dry_run,
                    "idempotency_key": "",
                    "reason": "broker_unavailable",
                    "detail": f"no broker server registered for {leg.broker!r}",
                }
            return await server.place_at_broker(
                ticker=ticker,
                qty=qty,
                side=side,
                price=price,
                account_id=leg.account_id,
                dry_run=dry_run,
                confirmation_token=leg.token,
            )

        legs = await asyncio.gather(
            *(_place_leg(leg) for leg in proposal.legs),
            return_exceptions=True,
        )
        results: list[dict[str, Any]] = []
        success_count = 0
        failure_count = 0
        for leg_proposal, leg in zip(proposal.legs, legs):
            name = leg_proposal.broker
            if isinstance(leg, BaseException):
                # Exception legs keep the full leg shape (account_id + reason
                # + detail), so renderers and completion tracking treat them
                # like any other failed leg.
                results.append(
                    {
                        "broker": name,
                        "account_id": leg_proposal.account_id,
                        "ok": False,
                        "dry_run": dry_run,
                        "idempotency_key": "",
                        "reason": "exception",
                        "detail": str(leg),
                        "error": str(leg),  # duplicate of `detail`, for clients that read `error`
                    }
                )
                failure_count += 1
            elif isinstance(leg, dict):
                # broker_unavailable leg from _place_leg — already leg-shaped.
                results.append(leg)
                failure_count += 1
            else:
                r = {
                    "broker": leg.broker,
                    "account_id": leg.account_id,
                    "ok": leg.ok,
                    "dry_run": leg.dry_run,
                    "idempotency_key": leg.idempotency_key,
                    "reason": leg.reason,
                    "detail": leg.detail,
                }
                results.append(r)
                if leg.ok:
                    success_count += 1
                else:
                    failure_count += 1
        return {
            "ticker": ticker,
            "side": side,
            "qty": qty,
            "dry_run": dry_run,
            "results": results,
            "success_count": success_count,
            "failure_count": failure_count,
        }

    @logged_tool(tool="router.place_order")
    async def place_order(
        self,
        *,
        ticker: str,
        qty: float,
        side: str,
        brokers: list[str] | str | None = None,
        price: float | None = None,
        dry_run: bool = True,
        proposal_id: str | None = None,
    ) -> dict[str, Any]:
        """Convenience: propose-then-execute in one call.

        - With no proposal_id + dry_run=True: propose + execute as dry-run preview.
        - With no proposal_id + dry_run=False: REJECTED (live order requires
          the explicit two-step propose / execute flow).
        - With proposal_id: skip propose, execute against the stored proposal.
        """
        if proposal_id is None and not dry_run:
            raise GateError(
                "live place_order requires a proposal_id from a prior "
                "propose_order call; auto-confirmed single-call live orders are "
                "explicitly forbidden (ISC-18)"
            )
        if proposal_id is None:
            proposal = await self.propose_order(
                ticker=ticker,
                qty=qty,
                side=side,
                brokers=brokers,
                price=price,
                dry_run=True,
            )
            proposal_id = proposal["proposal_id"]
        return await self.execute_order(
            proposal_id=proposal_id,
            dry_run=dry_run,
        )


__all__ = [

    "PermissiveAccountStatusProvider",
    "load_all_broker_specs",
    "ExecutionEngine",
]
