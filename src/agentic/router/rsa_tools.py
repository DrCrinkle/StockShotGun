"""The router's RSA and signal tools: `RsaService` behind the agent-facing
tool shapes, over an `ExecutionEngine` for holdings reads and sell proposals.

They live here, at the MCP adapter, not on the engine: the engine executes
orders and knows nothing of the RSA ledger, the signal calendars or EDGAR.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import settings
from brokers import holdings as holdings_reader
from execution.engine import AccountTargetError, ExecutionEngine
from execution.sell_plan import SweptPosition, plan_sell
from execution.telemetry import logged_tool
from enforcement import GateError
from orders.rsa_reader import ledger_reader
from rsa_domain.service import (
    EdgarFetch,
    InvalidSplitRatio,
    LoopLimit,
    RsaService,
    SignalScan,
    SignalSource,
    TradeRefused,
)
from rsa_domain.signals.edgar import SOURCE_NAME as EDGAR_SOURCE
from rsa_domain.sweep import status_summary


@dataclass
class RsaTools:
    engine: ExecutionEngine
    store_path: str = field(default_factory=settings.store_path)
    # None = the real calendars (`rsa_domain.service.default_signal_sources`).
    signal_sources: list[SignalSource] | None = None
    # None = search SEC EDGAR full-text search.
    edgar_fetcher: EdgarFetch | None = None

    def _rsa(self) -> RsaService:
        return RsaService(self.store_path)

    async def read_holdings(self, broker: str, symbol: str) -> Any:
        """The RSA service's holdings reader over the engine's brokers."""
        return await ledger_reader(self.engine)(broker, symbol)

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
        result = await self._sweep(trade_id, self.read_holdings, dry_run=dry_run)
        result.pop('_generation', None)
        return result

    async def _sweep(
        self, trade_id: int, read_holdings: Any, *, dry_run: bool
    ) -> dict[str, Any]:
        today = date.today()
        try:
            service = self._rsa()
            generation = service.loop_step(trade_id)
            sweep = await service.sweep_trade(
                trade_id,
                read_holdings,
                today=today,
                now=datetime.now(),
                persist=not dry_run,
            )
            service.loop_step(trade_id, generation=generation)
        except LoopLimit as exc:
            return {'ok': False, 'trade_id': trade_id, 'reason': 'loop_limit', 'detail': str(exc)}
        except LookupError:
            return {"ok": False, "reason": "trade_not_found", "trade_id": trade_id}
        except InvalidSplitRatio as e:
            return {
                "ok": False,
                "reason": "invalid_split_ratio",
                "detail": str(e),
                "trade_id": trade_id,
            }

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
            '_generation': generation,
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
        try:
            counts, leads = await self._rsa().scan_split_filings(
                lookback_days, datetime.now(), self.edgar_fetcher
            )
        except Exception as exc:  # noqa: BLE001 — fetch failure is routine, not fatal
            return {"ok": False, "error": str(exc), "source": EDGAR_SOURCE}
        return {"ok": True, "counts": counts, "leads": leads}

    @logged_tool(tool="router.find_split_filings")
    async def find_split_filings(
        self, ticker: str, lookback_days: int = 365
    ) -> dict[str, Any]:
        """Live lookup of one issuer's reverse-split filings, newest first,
        each with its document URL. Read-only and unstored: it finds the
        filings the agent must read, it does not read them."""
        try:
            cik, filings = await self._rsa().find_split_filings(ticker, lookback_days)
        except Exception as exc:  # noqa: BLE001 — fetch failure is routine, not fatal
            return {"ok": False, "error": str(exc), "source": EDGAR_SOURCE}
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
        The required positive limit applies to every proposed leg. Unpriced
        candidates are refused rather than sent as live market orders.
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
                broker: holdings_reader.quantity_by_account(holdings, ticker, include_empty=True)
                for (broker, symbol), holdings in reads.items()
                if symbol == ticker
            },
            self.engine.account_scoped,
        )

        if plan.groups:
            import math
            from decimal import Decimal, ROUND_CEILING
            if price is None or not math.isfinite(price) or price <= 0:
                return {'ok': False, 'reason': 'limit_price_required', 'trade_id': trade_id}
            notional = sum((
                Decimal(str(qty)) * Decimal(str(price)) * (
                    len(ids) if self.engine.account_scoped(name) else len(reads[(name, ticker)])
                )
                for qty, group in plan.groups.items() for name, ids in group.items()
            ), Decimal(0))
            try:
                self._rsa().loop_step(trade_id, generation=sweep_result['_generation'],
                                      cents=int((notional * 100).to_integral_value(rounding=ROUND_CEILING)))
            except LoopLimit as exc:
                return {'ok': False, 'trade_id': trade_id, 'reason': 'loop_limit', 'detail': str(exc)}

        proposals: list[dict[str, Any]] = []
        for qty, accounts in plan.groups.items():
            legs = [
                {"broker": broker, "account_id": account_id}
                for broker, ids in accounts.items()
                for account_id in ids
            ]
            try:
                proposal = await self.engine.propose(
                    ticker=ticker,
                    qty=qty,
                    side="sell",
                    brokers=list(accounts),
                    price=price,
                    dry_run=False,
                    accounts={
                        broker: ids
                        for broker, ids in accounts.items()
                        if self.engine.account_scoped(broker)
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

