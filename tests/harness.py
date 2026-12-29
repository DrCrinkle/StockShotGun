"""Builders shared by tests that drive the enforcement core and the engine.

Plain functions rather than fixtures so unittest.TestCase classes can use
them too.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from agentic.router.rsa_tools import RsaTools
from enforcement import AuditLog, EnforcementCore, ProposalStore
from enforcement.circuit_breaker import CircuitBreaker
from execution.engine import ExecutionEngine, PermissiveAccountStatusProvider
from brokers.registry import BrokerSpec, HoldingsFn, TradeFn, ValidateFn
from execution.in_process import InProcessBroker, ListAccountsFn, ResolvedBroker
from execution.ports import ExecutionResult
from rsa_domain.ledger import RsaStore
from rsa_domain.recap import AutomationRecapStore

# `fake_broker` hands its functions over directly, so the spec's refs are
# never resolved.
_UNRESOLVED_REF = "harness:fake_broker"


class FakeResponse:
    """An HTTP reply: status, JSON payload and text."""

    def __init__(self, status_code: int, payload: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text or str(payload)

    def json(self) -> Any:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def break_broker_modules(monkeypatch: Any, *names: str) -> None:
    """Make the named registry brokers' modules fail to import, as a missing
    SDK would, for one test. The registry's resolve caches are emptied for
    the test too, so a function an earlier test resolved cannot hide it."""
    import sys

    from brokers import registry

    monkeypatch.setattr(registry, "_resolve_cache", {})
    monkeypatch.setattr(registry, "_call_cache", {})
    for name in names:
        monkeypatch.setitem(sys.modules, registry.BROKERS[name].trade.partition(":")[0], None)


def make_core(
    directory: Path,
    *,
    threshold: int = 3,
    proposal_ttl_seconds: float = 60.0,
) -> EnforcementCore:
    """An EnforcementCore whose proposal store and audit log live in
    `directory`, with explicit breaker settings so no SSG_* env var leaks in."""
    return EnforcementCore(
        proposal_store=ProposalStore(directory / "proposals.sqlite"),
        audit=AuditLog(directory / "audit.jsonl"),
        breaker=CircuitBreaker(threshold=threshold, cooldown_seconds=10.0),
        proposal_ttl_seconds=proposal_ttl_seconds,
        require_fill_lookup=False,  # Synthetic brokers have no remote order history.
    )


def rsa_router(*, store_path: str, **engine_fields: Any) -> RsaTools:
    """The router's RSA tools over an `ExecutionEngine(**engine_fields)`; the
    engine itself is `.engine`."""
    return RsaTools(ExecutionEngine(**engine_fields), store_path=store_path)


def _engine_fields(core: EnforcementCore, brokers: tuple[ResolvedBroker, ...]) -> dict[str, Any]:
    return {
        "broker_servers": {b.name: InProcessBroker(b, core=core) for b in brokers},
        "core": core,
        "provider": PermissiveAccountStatusProvider(),
    }


def engine_on(core: EnforcementCore, *brokers: ResolvedBroker) -> ExecutionEngine:
    """An engine over `brokers` that shares `core`, with ample account state."""
    return ExecutionEngine(**_engine_fields(core, brokers))


def rsa_over(directory: Path, db_path: str | Path, *brokers: ResolvedBroker) -> RsaTools:
    """`rsa_router` over `brokers`, its core in `directory` and its ledger at `db_path`."""
    return rsa_router(store_path=str(db_path), **_engine_fields(make_core(directory), brokers))


def fake_broker(
    name: str,
    *,
    trade_fn: TradeFn,
    holdings_fn: HoldingsFn,
    validate_fn: ValidateFn | None = None,
    list_accounts_fn: ListAccountsFn | None = None,
    account_scoped: bool = False,
) -> ResolvedBroker:
    """A broker for `InProcessBroker` built from test doubles instead of the
    registry: the flags go on a registry `BrokerSpec` whose function refs are
    never resolved, and an omitted `list_accounts_fn` fans out one blind leg."""
    spec = BrokerSpec(
        name=name,
        credentials=(),
        trade=_UNRESOLVED_REF,
        # Scripted False represents a known refusal; lost replies raise.
        definitive_refusal=True,
        holdings=_UNRESOLVED_REF,
        session_getter=_UNRESOLVED_REF,
        rate_limit=1,
        account_scoped=account_scoped,
    )
    return ResolvedBroker(
        spec=spec,
        trade_fn=trade_fn,
        holdings_fn=holdings_fn,
        validate_fn=validate_fn,
        **({"list_accounts_fn": list_accounts_fn} if list_accounts_fn else {}),
    )


def logging_broker(name: str, trade_log: list[Any]) -> ResolvedBroker:
    """A broker that appends each trade to `trade_log` and holds 100 shares."""

    async def fake_trade(side: str, qty: float, ticker: str, price: float | None) -> Any:
        trade_log.append((name, side, qty, ticker, price))
        return True

    async def fake_holdings(ticker: str | None = None) -> Any:
        return {ticker or "ALL": 100.0}

    return fake_broker(name, trade_fn=fake_trade, holdings_fn=fake_holdings)


def seed_trade(
    store_path: str | Path,
    ticker: str,
    split_ratio: str,
    positions: list[tuple[str, str, int]],
    *,
    expected_split_date: str | None = None,
    now: datetime | None = None,
) -> tuple[int, list[int]]:
    """A ledger trade written the way production writes one
    (`RsaStore.record_trade`), from `(broker, account_id, pre_split_qty)`
    positions. Returns `(trade_id, position ids in the order given)`."""
    store = RsaStore(str(store_path))
    try:
        trade_id = store.record_trade(
            ticker,
            split_ratio,
            positions,
            expected_split_date=expected_split_date,
            now=now,
        )
        trade = store.load_trade(trade_id)
    finally:
        store.close()
    assert trade is not None
    return trade_id, [p.id for p in trade.positions]


# The pending_sell_triggers table as every store before round 5 created it
# (no `superseded_by`, no one-pending-per-ticker index). Frozen here, never
# read from `rsa_domain.db`, so a migration test keeps testing old files.
_PRE_ROUND5_TRIGGERS = """
CREATE TABLE pending_sell_triggers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL,
    reason TEXT NOT NULL,
    brokers_json TEXT NOT NULL,
    source_hash TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    executed_at TEXT
);
"""


def pre_round5_store(path: str | Path, triggers: list[tuple[str, str, str]]) -> None:
    """A store file as an older StockShotGun left it, holding `triggers`
    `(ticker, source_hash, status)`, each naming Public."""
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(_PRE_ROUND5_TRIGGERS)
        conn.executemany(
            "INSERT INTO pending_sell_triggers(ticker, reason, brokers_json, source_hash,"
            " status, created_at) VALUES (?, 'changed', '[\"Public\"]', ?, ?, '2026-11-01')",
            triggers,
        )
        conn.commit()
    finally:
        conn.close()


# The buy-signal side of a store as round 5 left it: buy signals keyed on the
# raw recap line (no `superseded_by`, no one-pending-per-terms index), the
# automation targets, and sell triggers already migrated by round 5. Frozen
# here, never read from `rsa_domain.db`.
_PRE_ROUND6_SIGNALS = """
CREATE TABLE buy_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL,
    target_date TEXT,
    ratio TEXT,
    round_num INTEGER,
    notes TEXT,
    signal_key TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    executed_at TEXT
);
CREATE TABLE automation_targets (
    kind TEXT NOT NULL,
    source_id INTEGER NOT NULL,
    broker TEXT NOT NULL,
    account_id TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL,
    note TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (kind, source_id, broker, account_id)
);
CREATE TABLE pending_sell_triggers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL,
    reason TEXT NOT NULL,
    brokers_json TEXT NOT NULL,
    source_hash TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    executed_at TEXT,
    superseded_by INTEGER
);
CREATE UNIQUE INDEX ux_pending_sell_triggers_one_per_ticker
    ON pending_sell_triggers(ticker) WHERE status = 'pending';
"""


def pre_round6_store(
    path: str | Path,
    buys: list[tuple[str, str | None, str | None, int | None, str, str]],
    targets: tuple[tuple[int, str, str, str], ...] = (),
) -> None:
    """A store file as round 5 left it, holding `buys` `(ticker, target_date,
    ratio, round_num, notes, status)`, ids from 1 in order, each under its own
    raw-line key, and buy `targets` `(signal id, broker, account_id, state)`."""
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(_PRE_ROUND6_SIGNALS)
        conn.executemany(
            "INSERT INTO buy_signals(ticker, target_date, ratio, round_num, notes, signal_key,"
            " status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, '2026-11-01T09:00:00')",
            [(*buy[:5], f"line-{n}", buy[5]) for n, buy in enumerate(buys, start=1)],
        )
        conn.executemany(
            "INSERT INTO automation_targets(kind, source_id, broker, account_id, state,"
            " updated_at) VALUES ('buy', ?, ?, ?, ?, '2026-11-01T09:00:00')",
            targets,
        )
        conn.commit()
    finally:
        conn.close()


# The buy-signal side of a store as round 6 left it: `superseded_by`, the
# one-pending-per-terms index over the terms as written (so "1:20" and
# "1 : 20" are two sets of terms), no canonical-terms marker. Frozen here,
# never read from `rsa_domain.db`.
_POST_ROUND6_SIGNALS = (
    _PRE_ROUND6_SIGNALS.replace(
        "    executed_at TEXT\n);\nCREATE TABLE automation_targets",
        "    executed_at TEXT,\n    superseded_by INTEGER\n);\nCREATE TABLE automation_targets",
    )
    + """
CREATE UNIQUE INDEX ux_buy_signals_one_pending_per_terms ON buy_signals(
    UPPER(ticker), IFNULL(target_date, ''), IFNULL(ratio, ''), IFNULL(round_num, '')
) WHERE status = 'pending';
"""
)


def post_round6_store(
    path: str | Path,
    buys: list[tuple[str, str | None, str | None, int | None, str, int | None]],
    targets: tuple[tuple[int, str, str, str], ...] = (),
) -> None:
    """A store file as round 6 left it, holding `buys` `(ticker, target_date,
    ratio, round_num, status, superseded_by)`, ids from 1 in order, and buy
    `targets` `(signal id, broker, account_id, state)`."""
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(_POST_ROUND6_SIGNALS)
        conn.executemany(
            "INSERT INTO buy_signals(ticker, target_date, ratio, round_num, notes, signal_key,"
            " status, superseded_by, created_at)"
            " VALUES (?, ?, ?, ?, '', ?, ?, ?, '2026-11-01T09:00:00')",
            [(*buy[:4], f"key-{n}", *buy[4:]) for n, buy in enumerate(buys, start=1)],
        )
        conn.executemany(
            "INSERT INTO automation_targets(kind, source_id, broker, account_id, state,"
            " updated_at) VALUES ('buy', ?, ?, ?, ?, '2026-11-01T09:00:00')",
            targets,
        )
        conn.commit()
    finally:
        conn.close()


def rows(store_path: str | Path, sql: str, *params: Any) -> list[sqlite3.Row]:
    """Raw rows from the store, for a test that must see exactly what was
    written. Production code reads through the stores, never this."""
    conn = sqlite3.connect(str(store_path))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def holdings_spec(
    name: str, qty_map: dict[str, float], *, account_scoped: bool = False
) -> ResolvedBroker:
    """A broker holding `qty_map` (symbol -> shares) in one account, "acc1",
    in the shape every real broker returns: {account_id: [position, ...]}.
    Trades always succeed. `account_scoped=True` simulates a broker like
    Fennel whose trade fn takes the leg's account_id, and whose account
    discovery reports "acc1"."""

    async def fake_trade(side, qty, ticker, price, account_id=None):
        return True

    async def accounts():
        return ["acc1"]

    async def fake_holdings(ticker=None):
        return {
            "acc1": [
                {"symbol": sym, "quantity": qty}
                for sym, qty in qty_map.items()
                if ticker is None or sym == ticker
            ]
        }

    return fake_broker(
        name,
        trade_fn=fake_trade,
        holdings_fn=fake_holdings,
        account_scoped=account_scoped,
        list_accounts_fn=accounts if account_scoped else None,
    )


def cli_ctx(**over: Any) -> SimpleNamespace:
    base = dict(output_format="json", mock_brokers=False, dry_run=False)
    base.update(over)
    return SimpleNamespace(**base)


def rejection(pid: str) -> ExecutionResult:
    return ExecutionResult.rejected(
        pid, False, "proposal_not_found", f"no proposal with id {pid}"
    )


def discovery_proposal(broker: str = "Fennel") -> dict[str, Any]:
    return {
        "proposal_id": "p1",
        "estimated_usd": 1.0,
        "leg_count": 1,
        "accounts_by_broker": {"Public": ["primary"]},
        "skipped_brokers": [
            {"broker": broker, "account_id": "", "reason": "account_discovery_failed",
             "detail": f"{broker}: spec is account_scoped but session "
             "yielded no real account_ids"}
        ],
    }


def engine_over(directory: Path, broker: ResolvedBroker) -> ExecutionEngine:
    return engine_on(make_core(directory), broker)


def seed_buys(db: str, *tickers: str) -> None:
    """Pending 1:10 buy signals, ids from 1 in order."""
    store = AutomationRecapStore(db)
    for ticker in tickers:
        store.conn.execute(
            "INSERT INTO buy_signals(ticker, target_date, ratio, round_num, notes,"
            " signal_key, status, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (ticker, None, "1:10", 1, "", f"k-{ticker}", "pending",
             datetime.now().isoformat()),
        )
    store.conn.commit()
    store.close()


def seed_sell(db: str, ticker: str, brokers_json: str = '["Public"]') -> None:
    store = AutomationRecapStore(db)
    store.conn.execute(
        "INSERT INTO pending_sell_triggers(ticker, reason, brokers_json, source_hash,"
        " status, created_at) VALUES (?,?,?,?,?,?)",
        (ticker, "new", brokers_json, f"h-{ticker}", "pending",
         datetime.now().isoformat()),
    )
    store.conn.commit()
    store.close()


def statuses(db: str, table: str) -> dict[int, str]:
    return {r["id"]: r["status"] for r in rows(db, f"SELECT id, status FROM {table} ORDER BY id")}
