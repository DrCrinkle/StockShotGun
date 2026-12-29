"""The commands that set a broker up for later runs: `setup` (credentials),
`webull-token` (an SMS-verified trade token) and `fidelity-login` (a saved
browser session). Each needs a human at the keyboard; `main` refuses them
under `--non-interactive`."""

import contextlib
import io
from typing import Any

from brokers import registry
from cli.common import check_brokers
from cli_runtime import CliRuntimeError, ExitCode

_SETUP_DONE = "Credentials setup complete. Please rerun the script with trade details."


async def run_setup(args, parser, context) -> tuple[ExitCode, dict[str, Any]]:
    from setup import setup

    check_brokers(args.broker or [], parser, context, among=registry.all_names())
    setup_logs: list[str] = []
    if context.output_format == "json":
        setup_out = io.StringIO()
        with contextlib.redirect_stdout(setup_out):
            setup(broker_filter=args.broker)
        setup_logs = [line for line in setup_out.getvalue().splitlines() if line.strip()]
    else:
        setup(broker_filter=args.broker)
        print(_SETUP_DONE)
    return ExitCode.SUCCESS, {"message": _SETUP_DONE, "logs": setup_logs}


async def run_webull_token(args, parser, context) -> tuple[ExitCode, dict[str, Any]]:
    from brokers.webull import WebullVerificationLocked, ensure_all_tokens

    try:
        results = await ensure_all_tokens(interactive=True)
    except WebullVerificationLocked as e:
        raise CliRuntimeError(str(e), ExitCode.AUTH_SESSION_FAILURE) from e
    if not results:
        raise CliRuntimeError("No Webull credentials configured", ExitCode.CONFIG_CREDENTIAL_MISSING)
    verified = [name for name, ok in results.items() if ok]
    failed = [name for name, ok in results.items() if not ok]
    if not verified:
        raise CliRuntimeError(
            f"Webull trade token was not verified for: {', '.join(failed)}",
            ExitCode.AUTH_SESSION_FAILURE,
        )
    if failed:
        print(f"⚠️  Not verified: {', '.join(failed)}")
    return ExitCode.SUCCESS, {
        "message": f"Webull trade token verified for: {', '.join(verified)}",
        "verified": verified,
        "failed": failed,
    }


async def run_fidelity_login(args, parser, context) -> tuple[ExitCode, dict[str, Any]]:
    from brokers.fidelity import fidelity_interactive_login

    if not await fidelity_interactive_login(headless=False):
        raise CliRuntimeError(
            "Fidelity interactive login did not complete; no session was saved",
            ExitCode.AUTH_SESSION_FAILURE,
        )
    return ExitCode.SUCCESS, {"message": "Fidelity session saved; later runs reuse it headlessly"}
