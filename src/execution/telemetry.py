"""F10 — structured logging for every MCP tool invocation.

Each outermost router or broker tool call emits one JSONL line to
`logs/mcp-{YYYY-MM-DD}.jsonl`:

  {
    "ts": "2026-05-27T18:42:01.123456+00:00",
    "tool": "place_at_broker",     // method name
    "broker": "Fennel",            // broker context when applicable
    "args": {...},                 // arg dict with secrets redacted
    "mode": "dry_run" | "live" | "standard",  // standard = no mode parameter
    "dry_run": true | false,       // explicit field — no arg-parsing required
    "ok": true | false,
    "duration_ms": 12.3,
    "result_summary": {...},       // small dict, no raw broker payload
    "error_reason": null | "..."   // GateError.reason if applicable
  }

Only proposal and idempotency key prefixes are retained for correlation.
Credential and token keys are dropped. Free text, account identifiers and
raw execution payloads are not safe to include even under ordinary keys.

The log file is one per UTC day. Rotation is filename-driven — no
size-based rotation here; the audit log + WAL story is separate (ISC-45).
"""

from __future__ import annotations

import functools
import inspect
import json
import threading
import time
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Awaitable, Callable

import settings
from enforcement.errors import GateError
from execution.ports import ExecutionResult, PlaceResult
from execution.redaction import is_credential_key

# gather() inherits the caller's context. Sibling top-level calls do not.
_in_tool = ContextVar("in_tool", default=False)
_PRIVATE_ARGS = {"account_id", "accounts", "recap_text", "reason", "execution", "detail", "notes"}


def _redact(value: Any) -> Any:
    """Recursively drop credential and token keys, mask private args, and keep
    only a prefix of proposal and idempotency keys."""
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        for k, v in value.items():
            ks = str(k).lower()
            if is_credential_key(ks) or "token" in ks or ks in {"authorization", "secret"}:
                continue
            if ks in _PRIVATE_ARGS:
                out[k] = "[redacted]"
            elif ks in {"proposal_id", "idempotency_key"} and v is not None:
                out[k] = v[:8] + "…" if isinstance(v, str) and len(v) > 8 else "…"
            else:
                out[k] = _redact(v)
        return out
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return "[redacted]"


def _summarize_result(result: Any) -> dict[str, Any]:
    """Compress an arbitrary tool result into a small log-friendly dict."""
    if isinstance(result, ExecutionResult):
        return {
            "shape": "dict",
            "ok": not result.is_rejected and not result.failure_count,
            "rejected": result.is_rejected,
            "success_count": result.success_count,
            "failure_count": result.failure_count,
        }
    if isinstance(result, PlaceResult):
        return {"shape": "PlaceResult", "ok": result.ok, "dry_run": result.dry_run}
    if isinstance(result, dict):
        # Holdings dictionaries are keyed by account ID: never copy arbitrary keys.
        summary: dict[str, Any] = {"shape": "dict", "len": len(result)}
        for k in ("ok", "success_count", "failure_count", "count", "leg_count"):
            if isinstance(result.get(k), (int, float)):
                summary[k] = result[k]
        # Fan-out reads return individual outcomes, not an aggregate ok flag.
        brokers = result.get("brokers")
        if isinstance(brokers, list) and brokers and all(
            isinstance(row, dict) and isinstance(row.get("ok"), bool) for row in brokers
        ):
            failures = sum(not row["ok"] for row in brokers)
            summary.update(ok=not failures, success_count=len(brokers) - failures, failure_count=failures)
        return summary
    if isinstance(result, list):
        return {"shape": "list", "len": len(result)}
    return {"shape": type(result).__name__}


class TelemetryLog:
    """Append-only JSONL writer with a daily-rotating filename.

    Default location is `logs/mcp-{YYYY-MM-DD}.jsonl` under the project root.
    Override via `SSG_MCP_LOG_DIR` env var. The writer is thread-safe under
    free-threaded Python via a `threading.Lock`.
    """

    def __init__(self, log_dir: str | Path | None = None):
        d = Path(
            log_dir if log_dir is not None else settings.mcp_log_dir()
        )
        d.mkdir(parents=True, exist_ok=True)
        self.dir = d
        self._lock = threading.Lock()

    def _path_for_today(self) -> Path:
        return self.dir / f"mcp-{datetime.now(UTC).date().isoformat()}.jsonl"

    def append(self, record: dict[str, Any]) -> None:
        with self._lock:
            with self._path_for_today().open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, separators=(",", ":"), default=str) + "\n")


_log_singleton: TelemetryLog | None = None
_log_singleton_lock = threading.Lock()


def telemetry_log() -> TelemetryLog:
    global _log_singleton
    with _log_singleton_lock:
        if _log_singleton is None:
            _log_singleton = TelemetryLog()
        return _log_singleton


def reset_telemetry_log() -> None:
    """Tests use this to point at a fresh logs dir before each case."""
    global _log_singleton
    with _log_singleton_lock:
        _log_singleton = None


def configure_telemetry_log(log_dir: str | Path) -> TelemetryLog:
    """Tests / runtime configuration: install a TelemetryLog at the given dir."""
    global _log_singleton
    with _log_singleton_lock:
        _log_singleton = TelemetryLog(log_dir)
        return _log_singleton


def logged_tool(
    *,
    tool: str,
) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
    """Emit one application event, not a second stream for nested fan-out."""

    def decorator(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        params = inspect.signature(fn).parameters
        positional_names = tuple(params)[1:]  # omit self
        default = params["dry_run"].default if "dry_run" in params else None

        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            if _in_tool.get():
                return await fn(*args, **kwargs)
            start = time.perf_counter()
            context = _in_tool.set(True)
            result: Any = None
            err_reason: str | None = None
            try:
                result = await fn(*args, **kwargs)
                return result
            except BaseException as exc:
                # Include cancellation, but never log an exception's free text.
                err_reason = exc.reason if isinstance(exc, GateError) else type(exc).__name__
                raise
            finally:
                _in_tool.reset(context)
                try:
                    duration_ms = (time.perf_counter() - start) * 1000.0
                    positional = dict(zip(positional_names, args[1:]))
                    dry_run = kwargs.get("dry_run", positional.get("dry_run", default))
                    mode = "standard"
                    if isinstance(dry_run, bool):
                        mode = "dry_run" if dry_run else "live"
                    summary = {"shape": "error"} if err_reason else _summarize_result(result)
                    broker = getattr(args[0], "broker", None) if args else None
                    telemetry_log().append({
                        "ts": datetime.now(UTC).isoformat(),
                        "tool": tool,
                        "broker": getattr(broker, "name", None),
                        "args": {
                            "positional": list(_redact(positional).values()),
                            "kwargs": _redact(kwargs),
                        },
                        "mode": mode,
                        "dry_run": dry_run is True,
                        "ok": err_reason is None and summary.get("ok", True) is not False,
                        "duration_ms": round(duration_ms, 3),
                        "result_summary": summary,
                        "error_reason": err_reason,
                    })
                except Exception:  # never fail the call because of logging
                    pass

        return wrapper

    return decorator
