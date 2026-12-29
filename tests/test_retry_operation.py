"""retry_operation retries what can succeed on a second try, and only that."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from brokers.base import HttpStatusError, retry_operation


def _failing(*errors: BaseException):
    """An operation that raises each error in turn, then returns "ok"."""
    calls: list[int] = []

    async def operation():
        calls.append(1)
        if len(calls) <= len(errors):
            raise errors[len(calls) - 1]
        return "ok"

    return operation, calls


@pytest.mark.parametrize(
    "error",
    [
        ConnectionError("reset"),
        TimeoutError(),
        httpx.ConnectError("refused"),
        HttpStatusError(503, "busy"),
        HttpStatusError(429, "slow down"),
    ],
)
def test_a_transient_failure_is_retried(error):
    operation, calls = _failing(error)
    assert asyncio.run(retry_operation(operation, delay=0)) == "ok"
    assert len(calls) == 2


@pytest.mark.parametrize(
    "error",
    [
        HttpStatusError(401, "bad token"),
        HttpStatusError(403, "forbidden"),
        RuntimeError("Login failed"),
        ValueError("bad response"),
    ],
)
def test_an_auth_or_logic_failure_is_raised_without_retrying(error):
    operation, calls = _failing(error, error)
    with pytest.raises(type(error)):
        asyncio.run(retry_operation(operation, delay=0))
    assert len(calls) == 1


def test_a_4xx_from_raise_for_status_is_not_retried():
    request = httpx.Request("POST", "https://example.invalid/token")
    error = httpx.HTTPStatusError(
        "401", request=request, response=httpx.Response(401, request=request)
    )
    operation, calls = _failing(error)
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(retry_operation(operation, delay=0))
    assert len(calls) == 1


def test_the_last_attempts_error_is_raised():
    operation, calls = _failing(*(ConnectionError(f"try {n}") for n in range(1, 4)))
    with pytest.raises(ConnectionError, match="try 3"):
        asyncio.run(retry_operation(operation, max_attempts=3, delay=0))
    assert len(calls) == 3
