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
