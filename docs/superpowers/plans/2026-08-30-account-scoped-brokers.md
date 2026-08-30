# Account-Scoped Broker Dispatch — Phase 1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the infrastructure that lets the engine address individual broker accounts, and pick the pilot broker — without migrating any broker yet.

**Architecture:** A new `--account Broker:id` selector parses into a per-broker account filter that `propose_order` applies after discovery. Two guards make the eventual per-broker migration safe: a static test that `multi_account` and `account_scoped_trade` never disagree, and a runtime assertion that a `multi_account` broker never silently degrades to the `"primary"` placeholder. No `BrokerSpec` flag changes in this phase, so runtime behavior is unchanged for every existing command.

**Tech Stack:** Python 3.14, uv, pytest (unittest-style TestCase classes), argparse, existing `ExecutionEngine` / `BrokerSpec` registry.

**Spec:** `specs/account-scoped-brokers.md` (decision + rationale: `docs/adr/0007-account-scoped-broker-dispatch.md`)

## Global Constraints

- Python 3.14 (`requires-python = ">=3.14"`). Dependencies via `uv sync`; there is no `requirements.txt`.
- **Run tests with `.venv/bin/python -m pytest`.** System `python3` lacks `h2` and will fail at import.
- Type-check with `uv run --python 3.14 mypy <files> --ignore-missing-imports`. A repo-wide `mypy .` fails on a pre-existing duplicate-`conftest` error unrelated to this work; check only the files you touched.
- `src/brokers/registry.py` is the single source of broker identity (ADR 0004). Do not add a second list of broker names anywhere.
- **No `BrokerSpec` flag is flipped in this plan.** `multi_account` and `account_scoped_trade` stay exactly as they are. Flipping them is Phase 2, one broker per commit, both flags in the same commit.
- Omitting `--account` means **every account at every selected broker** — today's behavior. No task may change the no-`--account` path.
- Tests are `unittest.TestCase` classes with `sys.path.insert(0, .../src)` at the top; follow `tests/test_broker_registry.py` and `tests/test_tui_broker_auth.py`.

---

## File Structure

| File | Responsibility |
|---|---|
| `src/cli/account_selector.py` (new) | Parse `Broker:id` strings into `dict[broker, list[account_id]]`. Pure, no I/O, no imports from `brokers`. |
| `tests/test_account_selector.py` (new) | Parsing and error cases for the above. |
| `tests/test_broker_registry.py` (modify) | Static invariant: the two flags never disagree. |
| `src/execution/in_process.py` (modify) | Runtime assertion in `list_accounts_at_broker`. |
| `tests/test_account_scoped_guards.py` (new) | Runtime assertion + engine account-filter behavior. |
| `src/execution/engine.py` (modify) | `propose_order(accounts=...)` filter, applied after `_discover_accounts`. |
| `src/main.py` (modify) | `--account` argparse entry. |
| `src/cli/trade.py` (modify) | Pass parsed selectors through to `propose_order`. |
| `docs/superpowers/notes/2026-08-30-loop-body-survey.md` (new) | Task 6 findings; names the pilot broker. |

---

### Task 1: Account selector parsing

**Files:**
- Create: `src/cli/account_selector.py`
- Test: `tests/test_account_selector.py`

**Interfaces:**
- Consumes: nothing.
- Produces: `parse_account_selectors(values: list[str] | None) -> dict[str, list[str]]` and `AccountSelectorError(ValueError)`. Task 5 calls it; Task 4 consumes the dict shape it returns.

- [ ] **Step 1: Write the failing test**

```python
"""Parsing for the --account selector (spec: specs/account-scoped-brokers.md)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cli.account_selector import AccountSelectorError, parse_account_selectors  # noqa: E402


class ParseAccountSelectorsTest(unittest.TestCase):
    def test_none_and_empty_mean_no_filter(self):
        self.assertEqual(parse_account_selectors(None), {})
        self.assertEqual(parse_account_selectors([]), {})

    def test_single_selector(self):
        self.assertEqual(
            parse_account_selectors(["SoFi:ACCT1001"]), {"SoFi": ["ACCT1001"]}
        )

    def test_multiple_accounts_at_one_broker_group_together(self):
        self.assertEqual(
            parse_account_selectors(["SoFi:ACCT1001", "SoFi:ACCT1002"]),
            {"SoFi": ["ACCT1001", "ACCT1002"]},
        )

    def test_multiple_brokers(self):
        self.assertEqual(
            parse_account_selectors(["SoFi:ACCT1001", "Fennel:acct0001"]),
            {"SoFi": ["ACCT1001"], "Fennel": ["acct0001"]},
        )

    def test_duplicates_are_collapsed_preserving_order(self):
        self.assertEqual(
            parse_account_selectors(["SoFi:b", "SoFi:a", "SoFi:b"]),
            {"SoFi": ["b", "a"]},
        )

    def test_surrounding_whitespace_is_tolerated(self):
        self.assertEqual(
            parse_account_selectors([" SoFi : ACCT1001 "]), {"SoFi": ["ACCT1001"]}
        )

    def test_bare_account_id_is_rejected_as_ambiguous(self):
        # Webull keys holdings profile:account_id precisely because ids collide.
        with self.assertRaises(AccountSelectorError) as ctx:
            parse_account_selectors(["ACCT1001"])
        self.assertIn("Broker:account_id", str(ctx.exception))

    def test_empty_broker_is_rejected(self):
        with self.assertRaises(AccountSelectorError):
            parse_account_selectors([":ACCT1001"])

    def test_empty_account_is_rejected(self):
        with self.assertRaises(AccountSelectorError):
            parse_account_selectors(["SoFi:"])

    def test_account_ids_containing_a_colon_are_preserved(self):
        # Webull's own "profile:account_id" form must survive the split.
        self.assertEqual(
            parse_account_selectors(["Webull:main:U123"]), {"Webull": ["main:U123"]}
        )

    def test_error_names_the_offending_value(self):
        with self.assertRaises(AccountSelectorError) as ctx:
            parse_account_selectors(["nonsense"])
        self.assertIn("nonsense", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m pytest tests/test_account_selector.py -q`
Expected: collection error, `ModuleNotFoundError: No module named 'cli.account_selector'`

- [ ] **Step 3: Write minimal implementation**

```python
"""Parse the CLI's `--account Broker:account_id` selectors.

Pure parsing, deliberately importing nothing from `brokers`: whether a named
broker exists, and whether it can accept an account, are separate questions
answered later against the registry (spec: specs/account-scoped-brokers.md).
"""

from __future__ import annotations


class AccountSelectorError(ValueError):
    """A malformed `--account` value. Raised before anything is proposed."""


def parse_account_selectors(values: list[str] | None) -> dict[str, list[str]]:
    """Turn `["SoFi:ACCT1001", ...]` into `{"SoFi": ["ACCT1001"]}`.

    Returns `{}` for None or an empty list, which means "no filter" — every
    account at every selected broker, the default the spec requires.

    Bare account ids are rejected rather than resolved: Webull already keys
    holdings `profile:account_id` because identical ids collide across logins,
    so there is no safe rule for resolving an unqualified id. Only the FIRST
    colon splits, so a Webull `profile:account_id` survives intact.
    """
    if not values:
        return {}

    selected: dict[str, list[str]] = {}
    for raw in values:
        value = (raw or "").strip()
        if ":" not in value:
            raise AccountSelectorError(
                f"--account {value!r} is not qualified by a broker. "
                "Use Broker:account_id (e.g. SoFi:ACCT1001); a bare account id "
                "is ambiguous across brokers."
            )
        broker, _, account = value.partition(":")
        broker = broker.strip()
        account = account.strip()
        if not broker:
            raise AccountSelectorError(f"--account {value!r} has an empty broker name")
        if not account:
            raise AccountSelectorError(f"--account {value!r} has an empty account id")
        bucket = selected.setdefault(broker, [])
        if account not in bucket:
            bucket.append(account)
    return selected
```

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/python -m pytest tests/test_account_selector.py -q`
Expected: `11 passed`

- [ ] **Step 5: Type-check**

Run: `uv run --python 3.14 mypy src/cli/account_selector.py tests/test_account_selector.py --ignore-missing-imports`
Expected: `Success: no issues found in 2 source files`

- [ ] **Step 6: Commit**

```bash
git add src/cli/account_selector.py tests/test_account_selector.py
git commit -m "feat(cli): parse --account Broker:id selectors

Pure parsing, no registry coupling. Bare account ids are rejected rather than
resolved: Webull already keys holdings profile:account_id because ids collide
across logins, so no safe resolution rule exists. Only the first colon splits,
so a Webull profile:account_id survives.

Spec: specs/account-scoped-brokers.md"
```

---

### Task 2: Static registry invariant — the two flags never disagree

**Files:**
- Modify: `tests/test_broker_registry.py` (append to the Consistency section, after `test_enabled_subset_of_all`)

**Interfaces:**
- Consumes: `registry.all_specs()` from Task 0 (existing code).
- Produces: nothing importable. This is a guard only.

- [ ] **Step 1: Write the failing test**

Append to `tests/test_broker_registry.py`:

```python
def test_multi_account_implies_account_scoped_trade():
    """ADR 0007's invariant, promoted from a prose warning on BrokerSpec.

    `multi_account=True` makes the engine send one leg per account. If the
    trade fn is still account-blind it ALSO fans out internally, so N accounts
    become N**2 live orders. The two flags must move together, in one commit.
    """
    for spec in registry.all_specs():
        if spec.multi_account:
            assert spec.account_scoped_trade, (
                f"{spec.name}: multi_account=True with account_scoped_trade=False "
                "multiplies live orders N -> N**2. Flip both together (ADR 0007)."
            )


def test_account_scoped_trade_without_multi_account_is_inert_not_broken():
    """The reverse pairing is legal: a scoped trade fn that nobody fans out to.

    This is the state a broker sits in between plan steps 1 and 3, so it must
    not fail the suite.
    """
    for spec in registry.all_specs():
        if spec.account_scoped_trade and not spec.multi_account:
            assert True, spec.name
```

- [ ] **Step 2: Run test to verify it passes against today's registry**

Run: `.venv/bin/python -m pytest tests/test_broker_registry.py -q -k multi_account`
Expected: `2 passed`. Today only Fennel sets either flag, and it sets both, so this is green from the start. That is intended: the guard exists to fail on a *future* mismatch.

- [ ] **Step 3: Prove the guard actually bites**

Temporarily edit `src/brokers/registry.py` and set Fennel's `account_scoped_trade=False`, leaving `multi_account=True`.

Run: `.venv/bin/python -m pytest tests/test_broker_registry.py -q -k multi_account`
Expected: FAIL with `Fennel: multi_account=True with account_scoped_trade=False`

- [ ] **Step 4: Revert the temporary edit**

Run: `git checkout src/brokers/registry.py`
Then: `.venv/bin/python -m pytest tests/test_broker_registry.py -q`
Expected: all pass, and `git status --short` shows no change to `registry.py`.

- [ ] **Step 5: Commit**

```bash
git add tests/test_broker_registry.py
git commit -m "test(registry): assert multi_account implies account_scoped_trade

ADR 0004 left the N -> N**2 order-multiplication hazard as a prose warning on
BrokerSpec. ADR 0007 promotes it to a test, because the failure mode is
duplicate live orders rather than a stack trace.

Verified the guard bites by temporarily unpairing Fennel's flags.

Spec: specs/account-scoped-brokers.md"
```

---

### Task 3: Runtime assertion — a multi-account broker must yield real ids

**Files:**
- Modify: `src/execution/in_process.py` (`BrokerServer.list_accounts_at_broker`, currently at line 229)
- Test: `tests/test_account_scoped_guards.py` (new)

**Interfaces:**
- Consumes: `BrokerServer.spec` (a `BrokerSpec`) and `spec.list_accounts_fn`.
- Produces: `AccountDiscoveryError(RuntimeError)` exported from `src/execution/in_process.py`. Nothing else consumes it in this plan.

- [ ] **Step 1: Write the failing test**

```python
"""Guards that make the per-broker migration safe (ADR 0007).

`session_manager_accounts` returns the placeholder `["primary"]` whenever a
session has no `account_ids`. A broker whose flags flip before its session
populates real ids therefore produces one leg addressed to "primary", which the
dispatch guard rejects with a message that reads as a broker problem rather
than a migration problem. This fails it loudly at discovery instead.
"""

from __future__ import annotations

import sys
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from execution.in_process import AccountDiscoveryError, BrokerServer  # noqa: E402


def run(coro):
    import asyncio

    return asyncio.run(coro)


def _spec(**overrides):
    """A minimal BrokerSpec-shaped object for the two flags under test."""
    from execution.in_process import BrokerSpec as RuntimeSpec

    base = RuntimeSpec(name="Test")  # type: ignore[call-arg]
    return replace(base, **overrides)


class AccountDiscoveryGuardTest(unittest.TestCase):
    def test_blind_broker_may_return_primary(self):
        async def accounts():
            return ["primary"]

        server = BrokerServer(_spec(multi_account=False, list_accounts_fn=accounts))
        self.assertEqual(run(server.list_accounts_at_broker()), ["primary"])

    def test_multi_account_broker_returning_only_primary_raises(self):
        async def accounts():
            return ["primary"]

        server = BrokerServer(
            _spec(
                name="Test",
                multi_account=True,
                account_scoped_trade=True,
                list_accounts_fn=accounts,
            )
        )
        with self.assertRaises(AccountDiscoveryError) as ctx:
            run(server.list_accounts_at_broker())
        self.assertIn("account_ids", str(ctx.exception))
        self.assertIn("Test", str(ctx.exception))

    def test_multi_account_broker_returning_empty_raises(self):
        async def accounts():
            return []

        server = BrokerServer(
            _spec(name="Test", multi_account=True, account_scoped_trade=True,
                  list_accounts_fn=accounts)
        )
        with self.assertRaises(AccountDiscoveryError):
            run(server.list_accounts_at_broker())

    def test_multi_account_broker_with_real_ids_passes_through(self):
        async def accounts():
            return ["A1", "A2", "A3"]

        server = BrokerServer(
            _spec(name="Test", multi_account=True, account_scoped_trade=True,
                  list_accounts_fn=accounts)
        )
        self.assertEqual(run(server.list_accounts_at_broker()), ["A1", "A2", "A3"])


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m pytest tests/test_account_scoped_guards.py -q`
Expected: collection error, `ImportError: cannot import name 'AccountDiscoveryError'`

**Note:** if `BrokerSpec` in `src/execution/in_process.py` is not a dataclass, or its constructor requires more fields, replace `_spec()` with a small local class exposing exactly `name`, `multi_account`, `account_scoped_trade` and `list_accounts_fn`. Read the class at `src/execution/in_process.py:110-135` before writing the helper; do not guess its field list.

- [ ] **Step 3: Write minimal implementation**

In `src/execution/in_process.py`, add near the other module-level exceptions:

```python
class AccountDiscoveryError(RuntimeError):
    """A multi-account broker produced no real account ids.

    `session_manager_accounts` falls back to `["primary"]` whenever a session
    has no `account_ids` field. For an account-blind broker that placeholder is
    correct. For one whose spec claims `multi_account=True` it means the
    migration's step 2 (populate the session) was skipped, and continuing would
    dispatch a leg addressed to "primary" that `place_at_broker` then rejects as
    `account_scoped_dispatch_unsupported` — a message that blames the broker
    rather than the migration. Fail here instead, where the cause is visible.
    """
```

Then replace the body of `list_accounts_at_broker`:

```python
    @logged_tool(tool="list_accounts_at_broker")
    async def list_accounts_at_broker(self) -> list[str]:
        """Return the account_ids this broker exposes for fan-out.

        Single-account brokers return `["primary"]` (the default). Multi-account
        brokers override by supplying a `list_accounts_fn` in their SPEC, and
        must yield real ids — see AccountDiscoveryError (ADR 0007).
        """
        accounts = await self.spec.list_accounts_fn()
        if self.spec.multi_account and (not accounts or accounts == ["primary"]):
            raise AccountDiscoveryError(
                f"{self.spec.name}: spec sets multi_account=True but account "
                f"discovery returned {accounts!r}. Its session initializer must "
                "populate real session['account_ids'] before the flags flip "
                "(ADR 0007, migration step 2 before step 3)."
            )
        return accounts
```

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/python -m pytest tests/test_account_scoped_guards.py -q`
Expected: `4 passed`

- [ ] **Step 5: Run the full suite — nothing else may change**

Run: `.venv/bin/python -m pytest -q`
Expected: all pass. Fennel is the only spec with `multi_account=True`, and its session populates real `account_ids`, so no existing path trips the new raise. **If a Fennel test fails here, stop and report it rather than weakening the guard** — that would mean Fennel's discovery is degraded today.

- [ ] **Step 6: Type-check**

Run: `uv run --python 3.14 mypy src/execution/in_process.py tests/test_account_scoped_guards.py --ignore-missing-imports`
Expected: `Success`

- [ ] **Step 7: Commit**

```bash
git add src/execution/in_process.py tests/test_account_scoped_guards.py
git commit -m "feat(execution): fail loudly when a multi_account broker yields no real ids

session_manager_accounts falls back to [\"primary\"] when a session has no
account_ids. That is correct for an account-blind broker and wrong for one
whose spec claims multi_account: the leg is then rejected downstream as
account_scoped_dispatch_unsupported, which reads as a broker fault rather than
a skipped migration step.

This is the dependency neither registry flag expresses (ADR 0007).

Spec: specs/account-scoped-brokers.md"
```

---

### Task 4: `propose_order` applies the account filter, and refuses brokers it cannot target

**Files:**
- Modify: `src/execution/engine.py` (`propose_order`, line 1233; the filter goes immediately after the `_discover_accounts` call at line 1254)
- Test: `tests/test_account_scoped_guards.py` (append a second class)

**Interfaces:**
- Consumes: `parse_account_selectors`' return shape from Task 1, `dict[str, list[str]]`.
- Produces: `ExecutionEngine.propose_order(..., accounts: dict[str, list[str]] | None = None)`, plus two module-level helpers and one exception in `src/execution/engine.py`: `filter_accounts_by_selection(accounts_by_broker, selection) -> dict[str, list[str]]`, `reject_untargetable_brokers(selection, account_scoped_brokers) -> None`, and `AccountTargetError(ValueError)`. Task 5 passes `accounts=` through.

- [ ] **Step 1: Write the failing test**

Append to `tests/test_account_scoped_guards.py`:

```python
from execution.engine import (  # noqa: E402
    AccountTargetError,
    filter_accounts_by_selection,
)


class FilterAccountsBySelectionTest(unittest.TestCase):
    DISCOVERED = {"SoFi": ["A1", "A2", "A3"], "Fennel": ["F1", "F2"]}

    def test_empty_selection_means_every_account(self):
        self.assertEqual(
            filter_accounts_by_selection(self.DISCOVERED, {}), self.DISCOVERED
        )
        self.assertEqual(
            filter_accounts_by_selection(self.DISCOVERED, None), self.DISCOVERED
        )

    def test_selection_narrows_one_broker_and_leaves_others_whole(self):
        self.assertEqual(
            filter_accounts_by_selection(self.DISCOVERED, {"SoFi": ["A2"]}),
            {"SoFi": ["A2"], "Fennel": ["F1", "F2"]},
        )

    def test_selection_preserves_discovery_order_not_argument_order(self):
        self.assertEqual(
            filter_accounts_by_selection(self.DISCOVERED, {"SoFi": ["A3", "A1"]}),
            {"SoFi": ["A1", "A3"], "Fennel": ["F1", "F2"]},
        )

    def test_unknown_account_is_rejected_with_the_valid_ids(self):
        with self.assertRaises(AccountTargetError) as ctx:
            filter_accounts_by_selection(self.DISCOVERED, {"SoFi": ["nope"]})
        message = str(ctx.exception)
        self.assertIn("nope", message)
        self.assertIn("A1", message)

    def test_unknown_broker_is_rejected(self):
        with self.assertRaises(AccountTargetError) as ctx:
            filter_accounts_by_selection(self.DISCOVERED, {"Schwab": ["S1"]})
        self.assertIn("Schwab", str(ctx.exception))

    def test_selecting_every_account_is_the_same_as_selecting_none(self):
        self.assertEqual(
            filter_accounts_by_selection(self.DISCOVERED, {"SoFi": ["A1", "A2", "A3"]}),
            self.DISCOVERED,
        )
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m pytest tests/test_account_scoped_guards.py -q`
Expected: collection error, `ImportError: cannot import name 'AccountTargetError'`

- [ ] **Step 3: Write minimal implementation**

In `src/execution/engine.py`, at module level near the other exceptions:

```python
class AccountTargetError(ValueError):
    """A `--account` selector named a broker or account that discovery did not.

    Raised before the intent is built, so nothing is proposed and no token is
    minted against a target that does not exist.
    """


def filter_accounts_by_selection(
    accounts_by_broker: dict[str, list[str]],
    selection: dict[str, list[str]] | None,
) -> dict[str, list[str]]:
    """Narrow discovered accounts to the operator's `--account` selection.

    An empty or absent selection returns discovery untouched — every account at
    every selected broker, which is the documented default (ADR 0007). Order
    follows discovery, not the order the operator typed, so the intent hash does
    not depend on argument order.
    """
    if not selection:
        return accounts_by_broker

    filtered: dict[str, list[str]] = {}
    for broker, discovered in accounts_by_broker.items():
        wanted = selection.get(broker)
        if wanted is None:
            filtered[broker] = discovered
            continue
        unknown = [a for a in wanted if a not in discovered]
        if unknown:
            raise AccountTargetError(
                f"--account named {', '.join(unknown)} at {broker}, which has "
                f"{', '.join(discovered) or 'no discovered accounts'}."
            )
        filtered[broker] = [a for a in discovered if a in wanted]

    unknown_brokers = [b for b in selection if b not in accounts_by_broker]
    if unknown_brokers:
        raise AccountTargetError(
            f"--account named broker(s) {', '.join(unknown_brokers)}, which are "
            f"not in this order's broker set ({', '.join(accounts_by_broker) or 'none'})."
        )
    return filtered
```

Then in `propose_order`, add the keyword argument and apply the filter:

```python
    async def propose_order(
        self,
        *,
        ticker: str,
        qty: float,
        side: str,
        brokers: list[str] | str | None = None,
        price: float | None = None,
        dry_run: bool = True,
        accounts: dict[str, list[str]] | None = None,
    ) -> dict[str, Any]:
```

and immediately after the existing `accounts_by_broker = await self._discover_accounts(names)` line:

```python
        accounts_by_broker = filter_accounts_by_selection(accounts_by_broker, accounts)
```

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/python -m pytest tests/test_account_scoped_guards.py -q`
Expected: `10 passed`

- [ ] **Step 5: Write the failing test for untargetable brokers**

The spec requires that naming an account on a still-blind broker fails at
pre-flight, saying *which* brokers cannot be targeted. Without this, the
selector reaches the filter, where a blind broker has only the placeholder
`["primary"]`, and the operator is told their real account id is not one of
SoFi's accounts — true but useless. Append to `tests/test_account_scoped_guards.py`:

```python
from execution.engine import reject_untargetable_brokers  # noqa: E402


class RejectUntargetableBrokersTest(unittest.TestCase):
    SCOPED = {"Fennel"}

    def test_no_selection_is_allowed(self):
        self.assertIsNone(reject_untargetable_brokers(None, self.SCOPED))
        self.assertIsNone(reject_untargetable_brokers({}, self.SCOPED))

    def test_scoped_broker_is_allowed(self):
        self.assertIsNone(
            reject_untargetable_brokers({"Fennel": ["F1"]}, self.SCOPED)
        )

    def test_blind_broker_is_refused_by_name(self):
        with self.assertRaises(AccountTargetError) as ctx:
            reject_untargetable_brokers({"SoFi": ["A1"]}, self.SCOPED)
        message = str(ctx.exception)
        self.assertIn("SoFi", message)
        self.assertIn("--account", message)

    def test_message_lists_every_blind_broker_sorted(self):
        with self.assertRaises(AccountTargetError) as ctx:
            reject_untargetable_brokers(
                {"SoFi": ["A1"], "Chase": ["C1"], "Fennel": ["F1"]}, self.SCOPED
            )
        self.assertIn("Chase, SoFi", str(ctx.exception))
```

- [ ] **Step 6: Implement the pre-flight rejection**

In `src/execution/engine.py`, beside `filter_accounts_by_selection`:

```python
def reject_untargetable_brokers(
    selection: dict[str, list[str]] | None,
    account_scoped_brokers: set[str],
) -> None:
    """Refuse `--account` for brokers whose trade fn cannot target one account.

    A blind broker places across every account at once, so there is no honest
    way to honor a per-account selection for it. Saying so by name is more use
    than letting the selector fail later against the "primary" placeholder.
    """
    if not selection:
        return
    blind = sorted(b for b in selection if b not in account_scoped_brokers)
    if blind:
        raise AccountTargetError(
            f"--account is not supported for {', '.join(blind)} yet: their trade "
            "functions place across every account at once. Omit --account for "
            "these brokers to use all of their accounts (ADR 0007, migration "
            "pending)."
        )
```

Then in `propose_order`, call it immediately BEFORE the filter added in Step 3:

```python
        reject_untargetable_brokers(
            accounts,
            {n for n in names if self.broker_servers[n].spec.account_scoped_trade},
        )
        accounts_by_broker = filter_accounts_by_selection(accounts_by_broker, accounts)
```

Run: `.venv/bin/python -m pytest tests/test_account_scoped_guards.py -q`
Expected: `14 passed`

- [ ] **Step 7: Run the full suite — the default path must be untouched**

Run: `.venv/bin/python -m pytest -q`
Expected: all pass. Every existing caller omits `accounts`, so `filter_accounts_by_selection` returns discovery unchanged.

- [ ] **Step 8: Type-check**

Run: `uv run --python 3.14 mypy src/execution/engine.py --ignore-missing-imports`
Expected: `Success`

- [ ] **Step 9: Commit**

```bash
git add src/execution/engine.py tests/test_account_scoped_guards.py
git commit -m "feat(execution): propose_order accepts an account selection

Applied immediately after _discover_accounts, so an unknown broker or account
is rejected before the intent is built and no token is minted against a target
that does not exist. Absent selection returns discovery untouched, which keeps
the no---account path byte-identical.

Filter output follows discovery order, not argument order, so the intent hash
does not depend on how the operator typed the flags.

Spec: specs/account-scoped-brokers.md"
```

---

### Task 5: Wire `--account` through the CLI

**Files:**
- Modify: `src/main.py` (beside the `--broker` argument, currently line 519-524)
- Modify: `src/cli/trade.py` (the `engine.propose_order(...)` call, currently around line 152)
- Test: `tests/test_account_selector.py` (append a wiring class)

**Interfaces:**
- Consumes: `parse_account_selectors` (Task 1), `propose_order(accounts=...)` (Task 4).
- Produces: an `--account` CLI flag. Nothing later in this plan consumes it.

- [ ] **Step 1: Write the failing test**

Append to `tests/test_account_selector.py`:

```python
class AccountFlagParsingTest(unittest.TestCase):
    """The flag exists, appends, and defaults to None (meaning every account)."""

    def _parse(self, argv):
        import main  # type: ignore[import-untyped]

        parser = main.build_parser()
        return parser.parse_args(argv)

    def test_account_flag_defaults_to_none(self):
        args = self._parse(["buy", "1", "KAPA"])
        self.assertIsNone(getattr(args, "account", None))

    def test_account_flag_appends(self):
        args = self._parse(
            ["buy", "1", "KAPA", "--account", "SoFi:A1", "--account", "SoFi:A2"]
        )
        self.assertEqual(args.account, ["SoFi:A1", "SoFi:A2"])

    def test_account_flag_coexists_with_broker(self):
        args = self._parse(
            ["buy", "1", "KAPA", "--broker", "SoFi", "--account", "SoFi:A1"]
        )
        self.assertEqual(args.broker, ["SoFi"])
        self.assertEqual(args.account, ["SoFi:A1"])
```

**Note:** `main.build_parser()` may not exist under that name. Before writing this test, run `grep -n "def .*parser\|ArgumentParser(" src/main.py` and use the real factory. If the parser is built inline inside `main()` with no reusable factory, extract one as part of this task — a parser you cannot construct in a test is why `--broker`'s behavior has no coverage today.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/python -m pytest tests/test_account_selector.py -q -k AccountFlag`
Expected: FAIL — `args.account` is None in the append case, or `build_parser` does not exist.

- [ ] **Step 3: Add the argparse entry**

In `src/main.py`, immediately after the `--broker` argument:

```python
    parser.add_argument(
        "--account",
        action="append",
        default=argparse.SUPPRESS if suppress_defaults else None,
        help=(
            "Account(s) to target, qualified by broker (e.g. --account SoFi:ACCT1001). "
            "Repeatable. Omit to use every account at every selected broker."
        ),
    )
```

- [ ] **Step 4: Pass the selection through in `src/cli/trade.py`**

Add the import at the top of `src/cli/trade.py`:

```python
from cli.account_selector import AccountSelectorError, parse_account_selectors
```

Immediately before the `proposal = await engine.propose_order(` call:

```python
    # Parse before proposing: a malformed selector must not mint a token.
    try:
        account_selection = parse_account_selectors(getattr(args, "account", None))
    except AccountSelectorError as exc:
        raise CliRuntimeError(str(exc), ExitCode.USAGE) from exc
```

and add the keyword to the call:

```python
            dry_run=is_rehearsal,
            accounts=account_selection,
```

**Note:** confirm the real name of the usage exit code with `grep -n "class ExitCode" -A 15 src/cli/*.py` and use it verbatim. Do not invent a member.

- [ ] **Step 5: Run tests**

Run: `.venv/bin/python -m pytest tests/test_account_selector.py -q`
Expected: `14 passed`

- [ ] **Step 6: Verify the default path is unchanged, end to end**

Run: `PYTHONPATH=src .venv/bin/python src/main.py buy 1 KAPA --broker SoFi --dry-run`
Expected: same output as before this plan — one leg, `Successful brokers: 1`, no orders placed.

Run: `PYTHONPATH=src .venv/bin/python src/main.py buy 1 KAPA --account SoFi:nope --dry-run`
Expected: a clear rejection naming `nope` and listing SoFi's real account ids, with no proposal minted.

- [ ] **Step 7: Full suite and type-check**

Run: `.venv/bin/python -m pytest -q`
Run: `uv run --python 3.14 mypy src/main.py src/cli/trade.py --ignore-missing-imports`
Expected: all pass, `Success`

- [ ] **Step 8: Commit**

```bash
git add src/main.py src/cli/trade.py tests/test_account_selector.py
git commit -m "feat(cli): --account Broker:id selector, repeatable

Omitting it means every account at every selected broker, which is exactly
today's behavior, so the default path is unchanged. Selectors are parsed before
propose_order runs, so a malformed value cannot mint a confirmation token.

No broker is migrated by this commit; every broker except Fennel is still
account-blind, so naming an account for one is rejected at proposal time.

Spec: specs/account-scoped-brokers.md"
```

---

### Task 6: Survey the eight loop bodies and choose the pilot

**Files:**
- Create: `docs/superpowers/notes/2026-08-30-loop-body-survey.md`
- Read only: `src/brokers/{robinhood,tradier,tastytrade,public,firstrade,schwab,sofi,webull}.py`

**Interfaces:**
- Consumes: nothing.
- Produces: a named pilot broker and a per-broker cost table, which the Phase 2 plan consumes. No code.

- [ ] **Step 1: Read each of the eight trade functions**

For each broker, answer these four questions in the notes file. Read the actual function; do not infer from the AST counts in the spec, which only established that a loop exists.

1. Does the loop body already call a single-account placement helper, or is the per-account work inlined?
2. Does the loop obtain real account ids, and from where — the session, or a fresh API call?
3. Does the session initializer populate `session["account_ids"]`? (The `session_manager_accounts` docstring claims Fennel, Robinhood, Schwab and Webull do. Verify rather than trust it.)
4. Does this broker actually have more than one account behind one login? If not, it is out of scope; record that and move on.

- [ ] **Step 2: Write the notes file**

Use this table, one row per broker, plus a paragraph per broker for anything the table cannot hold:

```markdown
# Loop-body survey — account-scoped migration (ADR 0007)

| Broker | Multi-account? | Single-account helper exists | account_ids in session | Step 1 cost | Step 2 cost |
|---|---|---|---|---|---|
| Robinhood | | | | | |
| Tradier | | | | | |
| TastyTrade | | | | | |
| Public | | | | | |
| Firstrade | | | | | |
| Schwab | | | | | |
| SoFi | | | | | |
| Webull | | | | | |

## Pilot

**Chosen:** <broker>

**Why:** <two or three sentences, arguing from the table>

**Rejected alternatives:** <one line each>
```

- [ ] **Step 3: Choose the pilot against stated criteria**

Rank by, in order: (a) has more than one account behind one login, (b) a single-account placement helper already exists, (c) session already populates `account_ids`, (d) cheap to verify live — a low share price and a play already planned at that broker.

Record the ranking. If two brokers tie, prefer the one whose next real RSA buy is soonest, because step 3 can only be proved by a real fill.

- [ ] **Step 4: Commit**

```bash
git add docs/superpowers/notes/2026-08-30-loop-body-survey.md
git commit -m "docs: loop-body survey, pilot broker for account-scoped migration

Answers the ADR 0007 open question 'which broker pilots this' from the code
rather than from the AST counts, which only established that a loop exists.

Spec: specs/account-scoped-brokers.md"
```

---

## Out of scope for this plan

Phase 2 — migrating an actual broker — needs its own plan, written once Task 6
names the pilot. It cannot be written now without placeholders, because the
per-broker code depends on which broker is chosen and what Task 6 finds inside
its loop.

Also out of scope, per the spec: per-account quantity, and any decision about
the client-class brokers (Wells Fargo, Chase, Fidelity) or the Redbridge factory
(BBAE, DSPAC).
