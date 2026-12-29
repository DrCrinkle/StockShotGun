from __future__ import annotations

import fcntl
import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
import threading
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from enforcement.errors import AuditChainBroken, GateError

GENESIS_HASH = "0" * 64

# Outcomes that prove no order was sent, so the leg's reservation is released.
_NOT_SENT_REASONS = ('broker_reported_failure', 'broker_login_failed', 'circuit_open', 'frozen_ticker')


@dataclass
class AuditEntry:
    ts: str
    kind: str
    intent_hash: str | None = None
    token: str | None = None
    broker: str | None = None
    account_id: str | None = None
    dry_run: bool = True
    result: str = "ok"
    reason: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    prev_hash: str = GENESIS_HASH
    this_hash: str = ""


def _compute_hash(entry_no_hash: dict[str, Any]) -> str:
    payload = json.dumps(entry_no_hash, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class AuditLog:
    """Tamper-evident JSONL log. Every line carries `prev_hash` referencing the
    previous line's `this_hash`. `verify()` walks the chain and reports breaks.

    Append-only. Thread-safe (lock around append + tail-read of prev_hash).
    Never log credentials; callers are responsible for redaction before write.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._locked = False

    @contextmanager
    def serialized(self) -> Iterator[None]:
        """Serialize admission and log writers across independent processes on this host."""
        with self._lock:
            if self._locked:
                yield
                return
            with self.path.open('a', encoding='utf-8') as stream:
                fcntl.flock(stream, fcntl.LOCK_EX)
                self._locked = True
                try:
                    yield
                finally:
                    self._locked = False

    def records(self) -> Iterator[dict[str, Any]]:
        with self.path.open(encoding='utf-8') as stream:
            for line in stream:
                if line.strip():
                    yield json.loads(line)

    def pending_orders(self) -> dict[str, dict[str, Any]]:
        """Replay tracked placements under serialized(); old boolean receipts have no lookup key."""
        pending: dict[str, dict[str, Any]] = {}
        for event in self.records():
            if event['dry_run']:
                continue
            extra = event['extra']
            if event['kind'] == 'execute' and event['result'] == 'ok' and extra.get('broker_order_id'):
                pending[extra['idempotency_key']] = event
            elif event['kind'] == 'fill_complete':
                pending.pop(extra['idempotency_key'], None)
        return pending

    def risk_state(self) -> tuple[str | None, dict[str, int]]:
        """Shared restart-safe state from the existing audit trail. Call under serialized()."""
        halt = None
        streaks: dict[str, int] = {}
        for event in self.records():
            if event['kind'] == 'operator_reset':
                halt = None
                streaks.clear()
            if event.get('dry_run'):
                continue
            if event['kind'] == 'execute' and event.get('broker'):
                broker = event['broker']
                if event['result'] == 'error':
                    streaks[broker] = streaks.get(broker, 0) + 1
                elif event['result'] == 'ok':
                    streaks[broker] = 0
            halt = halt or event.get('extra', {}).get('halt')
        return halt, streaks

    def _read_tail_hash(self) -> str:
        if not self.path.exists():
            return GENESIS_HASH
        last = GENESIS_HASH
        with self.path.open("r", encoding="utf-8") as f:
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    rec = json.loads(raw)
                    last = rec.get("this_hash", last)
                except json.JSONDecodeError:
                    continue
        return last

    def append(self, entry: AuditEntry) -> AuditEntry:
        with self.serialized():
            entry.ts = datetime.now(UTC).isoformat()
            entry.prev_hash = self._read_tail_hash()
            entry.this_hash = ""
            no_hash = asdict(entry)
            no_hash.pop("this_hash")
            entry.this_hash = _compute_hash(no_hash)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(asdict(entry), separators=(",", ":")) + "\n")
            return entry

    def verify(self) -> tuple[bool, int, str | None]:
        """Return (ok, lines_checked, first_break_message_or_None)."""
        if not self.path.exists():
            return True, 0, None
        prev = GENESIS_HASH
        count = 0
        with self.path.open("r", encoding="utf-8") as f:
            for lineno, raw in enumerate(f, 1):
                raw = raw.strip()
                if not raw:
                    continue
                count += 1
                try:
                    rec = json.loads(raw)
                except json.JSONDecodeError as e:
                    return False, count, f"line {lineno}: invalid JSON ({e})"
                if rec.get("prev_hash") != prev:
                    return False, count, f"line {lineno}: prev_hash mismatch"
                claimed = rec.get("this_hash", "")
                no_hash = {k: v for k, v in rec.items() if k != "this_hash"}
                expected = _compute_hash(no_hash)
                if claimed != expected:
                    return False, count, f"line {lineno}: this_hash mismatch"
                prev = claimed
        return True, count, None

    def require_intact(self) -> None:
        ok, _, msg = self.verify()
        if not ok:
            raise AuditChainBroken(f"audit log tamper detected: {msg}")

    def reserved_cash(self, pending: dict[str, float], observed_since: float | None = None) -> float:
        """Outstanding offers and unconfirmed buys are absent from a settled balance."""
        if not pending:
            return 0.0
        tracked: dict[str, str] = {}
        for event in self.records():
            if event.get('dry_run'):
                continue
            if event['kind'] == 'fill_complete':
                token = tracked.pop(event['extra']['idempotency_key'], None)
            elif event['kind'] == 'execute':
                token = event.get('token')
                if event['result'] == 'ok' and token:
                    # A halt reset is not proof an unidentifiable order stopped working.
                    if event['extra'].get('broker_order_id'):
                        tracked[event['extra']['idempotency_key']] = token
                        continue
                    if event['extra'].get('halt') == 'missing_fill_details':
                        continue
                if event['result'] != 'ok' and event.get('reason') not in _NOT_SENT_REASONS:
                    continue
            else:
                continue
            if not token or token not in pending:
                continue
            if (observed_since is not None and event.get('reason') not in _NOT_SENT_REASONS
                    and datetime.fromisoformat(event['ts']).timestamp() >= observed_since):
                raise GateError('Account snapshot is stale after another placement; refresh before proposing')
            pending.pop(token)
        return sum(pending.values())

    def sum_executed_usd_today(self, pending: dict[str, float] | None = None) -> float:
        """Today's live executions plus any outstanding commitments, counted exactly once.

        A confirmed outcome replaces the reservation even across a UTC day change.
        Missing replies and ambiguous failures stay reserved pending reconciliation.
        """
        outstanding = dict(pending or {})
        if not self.path.exists():
            return sum(outstanding.values())
        today = datetime.now(UTC).date().isoformat()
        total = 0.0
        with self.path.open("r", encoding="utf-8") as f:
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    rec = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if rec.get("kind") != "execute":
                    continue
                if rec.get("dry_run"):
                    continue
                if rec.get('result') == 'ok' or rec.get('reason') in _NOT_SENT_REASONS:
                    outstanding.pop(rec.get('token'), None)
                if rec.get("result") != "ok":
                    continue
                if not str(rec.get("ts", "")).startswith(today):
                    continue
                amt = rec.get("extra", {}).get("usd_amount")
                if isinstance(amt, (int, float)):
                    total += float(amt)
        return total + sum(outstanding.values())
