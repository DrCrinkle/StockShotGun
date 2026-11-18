"""BBAE broker integration (Redbridge Securities, via ``bbae_invest_api``)."""

import settings
import asyncio
import os
import traceback
from dataclasses import dataclass

from bbae_invest_api import BBAEAPI

import interaction
from brokers.base import format_qty

_NAME = "BBAE"


class _OrderRefused(Exception):
    """The order cannot be sent; the message says why."""


@dataclass(frozen=True)
class _PreparedOrder:
    account_number: str
    validation: dict  # BBAE's validate_buy / validate_sell reply


async def _prepare_order(broker, side, qty, ticker) -> _PreparedOrder:
    """The one preparation Trade sends and Validate reports on: the account,
    the shares available to sell, and BBAE's own validation of the order.
    Raises `_OrderRefused` when the order cannot be sent."""
    if side not in ("buy", "sell"):
        raise _OrderRefused(f"Invalid trade side: {side}")
    account_info = await asyncio.to_thread(broker.get_account_info)
    account_number = (account_info.get("Data") or {}).get("accountNumber")
    if not account_number:
        raise _OrderRefused(f"No {_NAME} account found")

    if side == "buy":
        validation = await asyncio.to_thread(
            broker.validate_buy, ticker, qty, 1, account_number
        )
    else:
        holdings_response = await asyncio.to_thread(
            broker.check_stock_holdings, ticker, account_number
        )
        available_qty = (holdings_response.get("Data") or {}).get("enableAmount", 0)
        if int(available_qty) < qty:
            raise _OrderRefused(
                f"Not enough shares to sell. Available: {available_qty}, Requested: {qty}"
            )
        validation = await asyncio.to_thread(
            broker.validate_sell, ticker, qty, account_number
        )
    return _PreparedOrder(account_number=account_number, validation=validation)


async def bbaeTrade(broker, side, qty, ticker, price):
    """Execute a trade on the broker.

    Returns:
        True: Trade executed successfully on at least one account
        False: Trade failed on all accounts
    """

    try:
        prepared = await _prepare_order(broker, side, qty, ticker)
        if side == "buy":
            # execute_buy hands back a failed validation without buying.
            response = await asyncio.to_thread(
                broker.execute_buy,
                ticker,
                qty,
                prepared.account_number,
                dry_run=False,
                validation_response=prepared.validation,
            )
        else:
            response = await asyncio.to_thread(
                broker.execute_sell,
                ticker,
                qty,
                prepared.account_number,
                price,
                dry_run=False,
            )

        if response.get("Outcome") == "Success":
            action_str = "Bought" if side == "buy" else "Sold"
            print(f"{action_str} {format_qty(qty)} shares of {ticker} on {_NAME}.")
            return True
        print(f"Failed to {side} {ticker}: {response.get('Message')}")
        return False
    except _OrderRefused as refused:
        print(f"{_NAME} {side} {ticker} not sent: {refused}")
        return False
    except Exception as e:
        print(f"Error trading {ticker} on {_NAME}: {str(e)}")
        traceback.print_exc()
        return False


async def bbaeValidate(broker, side, qty, ticker, price):
    """Validate order via BBAE's own order validation.

    Returns:
        (True, ""): Order is valid
        (False, reason): Order would fail
    """

    try:
        prepared = await _prepare_order(broker, side, qty, ticker)
    except _OrderRefused as refused:
        return (False, str(refused))
    except Exception as e:
        return (False, str(e).split("\n")[0][:100])
    if prepared.validation.get("Outcome") == "Success":
        return (True, "")
    return (False, str(prepared.validation.get("Message", "Validation failed"))[:100])


async def bbaeGetHoldings(broker, ticker=None):
    """Get holdings from the broker."""

    return await _get_broker_holdings(broker, _NAME, ticker)


async def _login_broker(broker_api, broker_name):
    """Log in, asking the operator for a CAPTCHA and an emailed code when
    BBAE wants them. Raises when the login fails."""
    await asyncio.to_thread(broker_api.make_initial_request)
    login_ticket = await asyncio.to_thread(broker_api.generate_login_ticket_email)

    if login_ticket.get("Data") is None:
        raise RuntimeError("Invalid response from generating login ticket")

    if login_ticket.get("Data").get("needSmsVerifyCode", False):
        if login_ticket.get("Data").get("needCaptchaCode", False):
            captcha_image = await asyncio.to_thread(broker_api.request_captcha)
            captcha_path = settings.PROJECT_ROOT / f"{broker_name}captcha.png"
            await asyncio.to_thread(captcha_image.save, captcha_path, format="PNG")
            captcha_input = await interaction.ask(
                f"CAPTCHA image saved to {captcha_path}. Please open it and type in the code: "
            )
            await asyncio.to_thread(
                broker_api.request_email_code, captcha_input=captcha_input
            )
        else:
            await asyncio.to_thread(broker_api.request_email_code)

        otp_code = await interaction.ask(f"Enter {broker_name} security code: ")
        login_ticket = await asyncio.to_thread(
            broker_api.generate_login_ticket_email, otp_code
        )

    login_response = await asyncio.to_thread(
        broker_api.login_with_ticket, login_ticket.get("Data").get("ticket")
    )
    if login_response.get("Outcome") != "Success":
        raise RuntimeError(f"Login failed. Response: {login_response}")


async def _get_broker_holdings(broker_api, broker_name, ticker=None):
    """Helper function to get holdings for BBAE"""
    try:
        holdings_data = {}
        holdings_response = await asyncio.to_thread(broker_api.get_account_holdings)

        if holdings_response.get("Outcome") != "Success":
            raise Exception(
                f"Failed to get holdings: {holdings_response.get('Message')}"
            )

        positions = holdings_response.get("Data", [])

        if ticker:
            positions = [pos for pos in positions if pos.get("Symbol") == ticker]

        account_info = await asyncio.to_thread(broker_api.get_account_info)
        account_number = account_info.get("Data").get("accountNumber")

        formatted_positions = [
            {
                "symbol": pos.get("Symbol", "Unknown"),
                "quantity": float(pos.get("CurrentAmount", 0)),
                "cost_basis": float(pos.get("CostPrice", 0)),
                "current_value": float(pos.get("Last", 0))
                * float(pos.get("CurrentAmount", 0)),
            }
            for pos in positions
            if float(pos.get("CurrentAmount", 0)) > 0
        ]

        holdings_data[account_number] = formatted_positions
        return holdings_data

    except Exception as e:
        raise RuntimeError(f"Error retrieving {broker_name} holdings: {e}") from e


async def get_bbae_session():
    broker = await asyncio.to_thread(
        BBAEAPI, os.getenv("BBAE_USER"), os.getenv("BBAE_PASS"),
        creds_path=f"{settings.TOKENS_DIR}/",
    )
    await _login_broker(broker, _NAME)
    print(f"✓ {_NAME} session initialized")
    return broker
