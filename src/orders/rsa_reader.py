"""The RSA domain's holdings reader over an engine's brokers."""

from __future__ import annotations

from typing import Any

from execution.engine import UnknownBroker
from rsa_domain.sweep import BrokerNotRegistered, HoldingsReader  # type: ignore[import-untyped]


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
