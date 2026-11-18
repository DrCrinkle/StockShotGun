"""Errors every broker shares, raised where a caller must record a failure."""

from __future__ import annotations


class BrokerLoginFailed(RuntimeError):
    """A broker has credentials but could not log in.

    Distinct from "not configured" (the session is ``None``, the broker is
    skipped): a failed login is an error, so a sweep reads ERROR and an order
    leg records a failure instead of a skip.
    """

    def __init__(self, broker: str, cause: BaseException) -> None:
        super().__init__(f"{broker} login failed: {cause}")
        self.broker = broker
        self.cause = cause
