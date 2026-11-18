"""The TUI's "Auth Browsers" button: run each selected broker's authenticate hook.

Which brokers need an interactive or out-of-band step, and what that step is,
is declared on `BrokerSpec.authenticate` and implemented in the broker module.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Optional

from brokers import registry

READY = "ready"
FAILED = "failed"
SKIPPED = "skipped"


def interactive_auth_brokers() -> list[str]:
    return [s.name for s in registry.enabled_specs() if s.authenticate]


async def authenticate_broker(
    broker_name: str,
    session: Any,
    *,
    progress: Optional[Callable[[str], None]] = None,
) -> tuple[str, str]:
    """Bring one broker to a usable session.

    Returns ``(status, message)``: ``ready``; ``failed`` with what the operator
    must do; or ``skipped`` when the broker is not configured. Never raises:
    one broker's dead browser must not abort the others.
    """
    if not session or not isinstance(session, dict):
        return (SKIPPED, "")
    spec = registry.get(broker_name)
    if spec is None or not spec.authenticate:
        return (SKIPPED, "")
    try:
        ok, message = await registry.resolve_authenticate(broker_name)(
            session, progress=progress
        )
    except Exception as exc:
        return (FAILED, f"{broker_name} auth failed: {exc}")
    return (READY, "") if ok else (FAILED, message)


async def log_in_and_authenticate(
    broker_name: str,
    get_session: Callable[[str], Awaitable[Any]],
    *,
    progress: Optional[Callable[[str], None]] = None,
) -> tuple[str, str]:
    """`authenticate_broker` after getting the broker's session, whose login
    may itself raise (a failed login): that broker fails, the rest go on."""
    try:
        session = await get_session(broker_name)
    except Exception as exc:
        return (FAILED, f"{broker_name} auth failed: {exc}")
    return await authenticate_broker(broker_name, session, progress=progress)
