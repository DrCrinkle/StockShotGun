"""Robinhood order placement: a 429 is retried, never reported as "Sold"."""
from __future__ import annotations

import asyncio
import importlib

import pytest

import brokers.robinhood as robinhood

orders = importlib.import_module("robin_stocks.robinhood.orders")


class FakeResponse:
    def __init__(self, status: int, body=None, headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


@pytest.fixture
def guard(monkeypatch: pytest.MonkeyPatch):
    """Install the guard over a scripted request_post; returns the call log."""
    sleeps: list[float] = []
    monkeypatch.setattr(robinhood.time, "sleep", sleeps.append)
    monkeypatch.setattr(robinhood, "_ORDER_POST_MIN_INTERVAL", 0.0)
    monkeypatch.setattr(orders, "_ssg_order_guard", False, raising=False)

    def install(responses: list):
        calls: list[dict] = []

        def scripted(url, payload=None, timeout=16, json=False, jsonify_data=True):
            calls.append({"url": url, "jsonify_data": jsonify_data})
            return responses[min(len(calls) - 1, len(responses) - 1)]

        monkeypatch.setattr(orders, "request_post", scripted)
        robinhood._install_order_post_guard()
        return calls

    install.sleeps = sleeps
    return install


ACCEPTED = {"id": "ord-1", "state": "queued"}


def test_429_is_retried_then_accepted(guard):
    calls = guard([FakeResponse(429, headers={"Retry-After": "7"}), FakeResponse(201, ACCEPTED)])
    assert orders.request_post("u", {"x": 1}, json=True) == ACCEPTED
    assert len(calls) == 2
    assert all(c["jsonify_data"] is False for c in calls)
    assert guard.sleeps == [7.0]  # honored Retry-After


def test_429_without_retry_after_backs_off_exponentially(guard):
    calls = guard([FakeResponse(429)] * 3 + [FakeResponse(201, ACCEPTED)])
    assert orders.request_post("u") == ACCEPTED
    assert len(calls) == 4
    assert guard.sleeps == [5.0, 10.0, 20.0]


def test_persistent_429_returns_none_after_bounded_attempts(guard):
    calls = guard([FakeResponse(429)])
    assert orders.request_post("u") is None
    assert len(calls) == robinhood._ORDER_RETRY_ATTEMPTS


@pytest.mark.parametrize("status", [500, 503])
def test_server_errors_are_never_retried(guard, status):
    # A 5xx may have placed the order; a blind retry could double it.
    calls = guard([FakeResponse(status, {"detail": "boom"})])
    orders.request_post("u")
    assert len(calls) == 1


def test_400_body_passes_through_for_the_caller_to_judge(guard):
    calls = guard([FakeResponse(400, {"detail": "Order quantity too small"})])
    assert orders.request_post("u") == {"detail": "Order quantity too small"}
    assert len(calls) == 1


def test_request_error_none_passes_through(guard):
    guard([None])
    assert orders.request_post("u") is None


def test_jsonify_false_returns_the_response(guard):
    ok = FakeResponse(201, ACCEPTED)
    guard([ok])
    assert orders.request_post("u", jsonify_data=False) is ok


def test_install_is_idempotent(guard):
    calls = guard([FakeResponse(201, ACCEPTED)])
    wrapped = orders.request_post
    robinhood._install_order_post_guard()
    assert orders.request_post is wrapped
    orders.request_post("u")
    assert len(calls) == 1


@pytest.mark.parametrize(
    "result, accepted",
    [
        (ACCEPTED, True),
        ({"id": "x", "state": "filled"}, True),
        (None, False),
        ({"detail": "Order quantity too small"}, False),
        ({"id": "x", "state": "rejected", "reject_reason": "no shares"}, False),
        ("garbage", False),
    ],
)
def test_order_accepted(result, accepted):
    assert robinhood._order_accepted(result)[0] is accepted


@pytest.mark.parametrize("result, expected", [(ACCEPTED, True), (None, False), ({"detail": "x"}, False)])
def test_submit_reports_sold_only_for_accepted_orders(result, expected, capsys):
    account = {"account_number": "123", "brokerage_account_type": "individual"}

    def order_fn(**kwargs):
        return result

    ok = asyncio.run(
        robinhood._submit_order_for_account(account, order_fn, {"symbol": "MPU"}, "sell", "MPU")
    )
    assert ok is expected
    out = capsys.readouterr().out
    assert ("Sold MPU" in out) is expected
