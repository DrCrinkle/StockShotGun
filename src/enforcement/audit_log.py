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

from enforcement.errors import AuditChainBroken

GENESIS_HASH = "0" * 64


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
        self._lock = threading.Lock()

    @contextmanager
    def serialized(self) -> Iterator[None]:
        """Serialize admission and log writers across independent processes on this host."""
        with self._lock, self.path.open('a', encoding='utf-8') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            yield  # closing this descriptor releases the lock, including on error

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
                if rec.get('result') == 'ok' or rec.get('reason') in ('broker_reported_failure', 'broker_login_failed', 'circuit_open'):
                    outstanding.pop(rec.get('token'), None)
                if rec.get("result") != "ok":
                    continue
                if not str(rec.get("ts", "")).startswith(today):
                    continue
                amt = rec.get("extra", {}).get("usd_amount")
                if isinstance(amt, (int, float)):
                    total += float(amt)
        return total + sum(outstanding.values())
