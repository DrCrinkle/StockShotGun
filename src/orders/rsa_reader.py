"""The RSA domain's holdings reader over an engine's brokers."""

from __future__ import annotations

from typing import Any

from execution.engine import UnknownBroker
from rsa_domain.sweep import BrokerNotRegistered, HoldingsReader
from rsa_domain.ledger import RsaStore
from brokers.accounts import is_blind
from enforcement import BrokerAccount, GateError


def ledger_quantities(store_path: str, ticker: str, targets: tuple[BrokerAccount, ...]) -> dict[BrokerAccount, float]:
    """Compare each selected account to the *previous* durable observation, never this read."""
    ledger = RsaStore(store_path)
    from datetime import datetime
    from rsa_domain.ledger import LedgerPosition
    positions: dict[BrokerAccount, list[LedgerPosition]] = {target: [] for target in targets}
    selected = {t.broker for t in targets}
    try:
        ledger.conn.execute('BEGIN')
        for trade in ledger.replay_candidates(ticker, legacy_only=False):
            for p in trade.positions:
                if p.is_sold or p.broker not in selected:
                    continue
                if is_blind(p.account_id):
                    raise GateError(f'{p.broker}: ledger position cannot be attributed to an account')
                target = BrokerAccount(p.broker, p.account_id)
                if target in positions:
                    positions[target].append(p)
    finally:
        ledger.close()
    result: dict[BrokerAccount, float] = {}
    for target, lots in positions.items():
        # A sweep reads the whole account, even when several trades share a symbol.
        observed = [(datetime.fromisoformat(p.last_checked).timestamp(), p.observed_qty)
                    for p in lots if p.last_checked and p.observed_qty is not None]
        last = max((t for t, _ in observed), default=float('-inf'))
        quantities = {q for t, q in observed if t == last}
        if len(quantities) > 1:
            raise GateError('Conflicting ledger observations at the same timestamp')
        result[target] = next(iter(quantities), 0.0) + sum(
            p.pre_split_qty for p in lots if datetime.fromisoformat(p.created_at).timestamp() > last
        )
    return result


def ledger_reader(engine: Any) -> HoldingsReader:
    """`engine.read_holdings` in the RSA domain's terms: a broker the engine
    does not run is `BrokerNotRegistered` (nothing was tried), not a failed
    read."""

    async def read(broker: str, symbol: str) -> Any:
        try:
            return await engine.read_holdings(broker, symbol)
        except UnknownBroker:
            raise BrokerNotRegistered() from None

    return read
