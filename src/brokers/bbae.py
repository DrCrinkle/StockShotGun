"""BBAE broker integration (Redbridge Securities, via ``bbae_invest_api``)."""

import settings
import asyncio
import os
import traceback

from bbae_invest_api import BBAEAPI

import interaction
from brokers.base import format_qty, rate_limiter

_NAME = "BBAE"


async def bbaeTrade(side, qty, ticker, price):
    """Execute a trade on the broker.

    Returns:
        True: Trade executed successfully on at least one account
        False: Trade failed on all accounts
        None: No credentials supplied
    """
    await rate_limiter.wait_if_needed(_NAME)

    from brokers.session_manager import session_manager

    broker = await session_manager.get_session(_NAME)
    if not broker:
        print(f"No {_NAME} credentials supplied, skipping")
        return None

    success_count = 0
    failure_count = 0

    try:
        account_info = await asyncio.to_thread(broker.get_account_info)
        account_number = account_info.get("Data").get("accountNumber")

        if not account_number:
            print(f"Failed to retrieve account number from {_NAME}.")
            return False

        if side == "buy":

            def _validate_and_buy():
                v = broker.validate_buy(ticker, qty, 1, account_number)
                return broker.execute_buy(
                    ticker, qty, account_number, dry_run=False, validation_response=v
                )

            response = await asyncio.to_thread(_validate_and_buy)
        elif side == "sell":
            holdings_response = await asyncio.to_thread(
                broker.check_stock_holdings, ticker, account_number
            )
            available_qty = holdings_response.get("Data").get("enableAmount", 0)

            if int(available_qty) < qty:
                print(
                    f"Not enough shares to sell. Available: {available_qty}, Requested: {qty}"
                )
                return False

            def _validate_and_sell():
                broker.validate_sell(ticker, qty, account_number)
                return broker.execute_sell(
                    ticker, qty, account_number, price, dry_run=False
                )

            response = await asyncio.to_thread(_validate_and_sell)
        else:
            print(f"Invalid trade side: {side}")
            return False

        if response.get("Outcome") == "Success":
            action_str = "Bought" if side == "buy" else "Sold"
            print(f"{action_str} {format_qty(qty)} shares of {ticker} on {_NAME}.")
            success_count += 1
        else:
            print(f"Failed to {side} {ticker}: {response.get('Message')}")
            failure_count += 1
    except Exception as e:
        print(f"Error trading {ticker} on {_NAME}: {str(e)}")
        traceback.print_exc()
        failure_count += 1

    return success_count > 0


async def bbaeValidate(side, qty, ticker, price):
    """Validate order via broker dry-run.

    Returns:
        (True, ""): Order is valid
        (False, reason): Order would fail
        (None, ""): No credentials
    """
    await rate_limiter.wait_if_needed(_NAME)

    from brokers.session_manager import session_manager

    broker = await session_manager.get_session(_NAME)
    if not broker:
        return (None, "")

    try:
        account_info = await asyncio.to_thread(broker.get_account_info)
        account_number = account_info.get("Data", {}).get("accountNumber")
        if not account_number:
            return (False, "No account found")

        if side == "buy":

            def _validate_and_dry_run():
                v = broker.validate_buy(ticker, qty, 1, account_number)
                return broker.execute_buy(
                    ticker, qty, account_number, dry_run=True, validation_response=v
                )

            response = await asyncio.to_thread(_validate_and_dry_run)
        else:
            holdings_response = await asyncio.to_thread(
                broker.check_stock_holdings, ticker, account_number
            )
            available_qty = holdings_response.get("Data", {}).get("enableAmount", 0)
            if int(available_qty) < qty:
                return (False, f"Insufficient shares ({available_qty} available)")
            validation = await asyncio.to_thread(
                broker.validate_sell, ticker, qty, account_number
            )
            if validation.get("Outcome") != "Success":
                return (
                    False,
                    validation.get("Message", "Sell validation failed")[:100],
                )
            return (True, "")

        if response.get("Outcome") == "Success":
            return (True, "")
        return (False, response.get("Message", "Validation failed")[:100])
    except Exception as e:
        return (False, str(e).split("\n")[0][:100])


async def bbaeGetHoldings(ticker=None):
    """Get holdings from the broker."""
    await rate_limiter.wait_if_needed(_NAME)

    from brokers.session_manager import session_manager

    broker = await session_manager.get_session(_NAME)
    if not broker:
        print(f"No {_NAME} credentials supplied, skipping")
        return None

    return await _get_broker_holdings(broker, _NAME, ticker)


async def _login_broker(broker_api, broker_name):
    """Helper function to handle login flow for BBAE"""
    try:
        await asyncio.to_thread(broker_api.make_initial_request)
        login_ticket = await asyncio.to_thread(broker_api.generate_login_ticket_email)

        if login_ticket.get("Data") is None:
            raise Exception("Invalid response from generating login ticket")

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
            raise Exception(f"Login failed. Response: {login_response}")

        return True

    except interaction.InteractionRequired:
        raise
    except Exception as e:
        print(f"Error logging into {broker_name}: {e}")
        return False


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
        print(f"Error retrieving {broker_name} holdings: {e}")
        traceback.print_exc()
        return None


async def get_bbae_session():
    broker = await asyncio.to_thread(
        BBAEAPI, os.getenv("BBAE_USER"), os.getenv("BBAE_PASS"),
        creds_path=f"{settings.TOKENS_DIR}/",
    )
    if not await _login_broker(broker, _NAME):
        return None
    print(f"✓ {_NAME} session initialized")
    return broker
