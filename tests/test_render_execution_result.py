"""Rendering an execution for the CLI and TUI.

`render_execution_result` / `aggregate_execution_results`
(src/orders/submission.py) turn the engine's typed `ExecutionResult` into the
`{successful, failed, skipped, statuses}` dict that
`cli_runtime.compute_trade_exit_code` and the printers read.

Pinned semantics (see `render_execution_result`'s docstring):
  1. Counts are per LEG, not per broker.
  2. A leg is labelled `"Broker"` when its account is the blind placeholder
     (or empty), `"Broker:account_id"` otherwise.
  3. `action` comes from the execution's `side`.
  4. A rejected execution has no legs, so it renders 0/0/0 and carries its
     `reason`/`detail` on the status entry.
  5. `aggregate_execution_results` sums counts and concatenates `statuses`.
  6. `dry_run` does not change shape or counts.
"""

from __future__ import annotations

from cli_runtime import ExitCode, compute_trade_exit_code
from execution.ports import ExecutionResult, PlaceResult
from orders.submission import aggregate_execution_results, render_execution_result


def _leg(broker, account_id, ok, reason=None, detail="placed", dry_run=False):
    return PlaceResult(
        broker=broker,
        account_id=account_id,
        ok=ok,
        dry_run=dry_run,
        idempotency_key="idem-1",
        reason=reason,
        detail=detail,
    )


def _execution(*legs, ticker="TSLA", side="buy", dry_run=False):
    return ExecutionResult(
        proposal_id="p", dry_run=dry_run, ticker=ticker, side=side, qty=1, legs=tuple(legs)
    )


def _rejected(reason="proposal_not_found", detail="no proposal with id prop-123"):
    return ExecutionResult.rejected("prop-123", False, reason, detail)


def test_multi_account_counts_are_per_leg_not_per_broker():
    rendered = render_execution_result(
        _execution(
            _leg("Robinhood", "taxable", ok=True),
            _leg("Robinhood", "ira", ok=False, reason="freeze_list"),
            _leg("Public", "primary", ok=True),
        )
    )

    assert (rendered["successful"], rendered["failed"], rendered["skipped"]) == (2, 1, 0)
    (status,) = rendered["statuses"]
    assert status["ticker"] == "TSLA"
    assert status["action"] == "buy"
    assert status["successful"] == ["Robinhood:taxable", "Public"]
    assert status["failed"] == ["Robinhood:ira"]
    assert status["skipped"] == []


def test_blind_and_empty_account_labels_collapse_to_bare_broker_name():
    rendered = render_execution_result(
        _execution(
            _leg("Public", "primary", ok=True),
            _leg("Fennel", "", ok=True),
            _leg("Robinhood", "ira", ok=True),
            ticker="AAPL",
            side="sell",
        )
    )

    assert rendered["statuses"][0]["successful"] == ["Public", "Fennel", "Robinhood:ira"]


def test_single_account_rendering_is_exact():
    rendered = render_execution_result(
        _execution(_leg("Public", "primary", ok=True), _leg("Robinhood", "primary", ok=True))
    )

    assert rendered == {
        "successful": 2,
        "failed": 0,
        "skipped": 0,
        "statuses": [
            {
                "ticker": "TSLA",
                "action": "buy",
                "successful": ["Public", "Robinhood"],
                "failed": [],
                "skipped": [],
            }
        ],
    }


def test_a_rejection_renders_zero_counts_and_carries_reason_and_detail():
    rendered = render_execution_result(_rejected())

    assert (rendered["successful"], rendered["failed"], rendered["skipped"]) == (0, 0, 0)
    (status,) = rendered["statuses"]
    assert status["successful"] == status["failed"] == status["skipped"] == []
    assert status["ticker"] is None and status["action"] is None
    assert status["reason"] == "proposal_not_found"
    assert status["detail"] == "no proposal with id prop-123"


def test_aggregate_sums_counts_and_concatenates_statuses():
    r1 = render_execution_result(_execution(_leg("Public", "primary", ok=True)))
    r2 = render_execution_result(
        _execution(
            _leg("Robinhood", "taxable", ok=False, reason="freeze_list"),
            _leg("Robinhood", "ira", ok=True),
            ticker="AAPL",
            side="sell",
        )
    )
    r3 = render_execution_result(_rejected("dry_run_mismatch", "mismatch"))

    aggregated = aggregate_execution_results([r1, r2, r3])

    assert (aggregated["successful"], aggregated["failed"], aggregated["skipped"]) == (2, 1, 0)
    assert aggregated["statuses"] == r1["statuses"] + r2["statuses"] + r3["statuses"]


def test_aggregate_of_nothing_is_zeroed():
    assert aggregate_execution_results([]) == {
        "successful": 0, "failed": 0, "skipped": 0, "statuses": []
    }


def test_a_dry_run_renders_like_live():
    live = _execution(_leg("Public", "primary", ok=True))
    dry = _execution(_leg("Public", "primary", ok=True, dry_run=True), dry_run=True)

    assert render_execution_result(live) == render_execution_result(dry)


def test_exit_codes_follow_the_leg_counts():
    ok = _leg("Public", "primary", ok=True)
    bad = _leg("Robinhood", "primary", ok=False, reason="rejected")

    assert compute_trade_exit_code(render_execution_result(_execution(ok, ok))) == ExitCode.SUCCESS
    assert (
        compute_trade_exit_code(render_execution_result(_execution(ok, bad)))
        == ExitCode.PARTIAL_BROKER_FAILURE
    )
    assert (
        compute_trade_exit_code(render_execution_result(_execution(bad, bad)))
        == ExitCode.FULL_BROKER_FAILURE
    )


def test_a_rejection_rendered_alone_reads_as_success_so_callers_must_branch_first():
    """The footgun `render_execution_result`'s docstring names: 0/0/0 is
    SUCCESS to `compute_trade_exit_code`. Callers check `is_rejected` before
    rendering (`OrderOutcome.rendered`, `cli.common.submit`); never fix this
    by inventing a count."""
    assert compute_trade_exit_code(render_execution_result(_rejected())) == ExitCode.SUCCESS


def test_an_execution_with_no_legs_renders_zeros_without_a_reason():
    rendered = render_execution_result(_execution(ticker="X"))

    assert (rendered["successful"], rendered["failed"], rendered["skipped"]) == (0, 0, 0)
    assert "reason" not in rendered["statuses"][0]
