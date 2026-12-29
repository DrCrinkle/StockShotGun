"""`health`: each broker's configuration readiness (credentials, its own
readiness probe), without placing or reading anything."""

from typing import Any

from brokers import registry
from cli.common import check_brokers
from cli_runtime import ExitCode
from execution.in_process import BrokerUnavailable, load_broker


async def run_health(args, parser, context) -> tuple[ExitCode, dict[str, Any]]:
    brokers_to_check = (
        check_brokers(args.broker, parser, context, among=registry.all_names())
        if args.broker
        else registry.enabled_names()
    )
    enabled = set(registry.enabled_names())

    broker_health: list[dict[str, Any]] = []
    summaries: dict[str, list[str]] = {}
    ready_count = 0
    for broker_name in brokers_to_check:
        spec = registry.BROKERS[broker_name]
        missing_env_vars = spec.missing_credentials()
        credentials_present = not missing_env_vars
        broker_details: dict[str, Any] = {}
        # Every enabled spec names a trade and a holdings fn; one whose
        # module fails to load has neither (the engine holds it unavailable,
        # through the same `load_broker`). Loaded under `--mock-brokers` too:
        # its readiness probe is resolved only for a broker that loaded, the
        # one decision whatever the mode.
        loaded = load_broker(spec) if broker_name in enabled else None
        unavailable = str(loaded) if isinstance(loaded, BrokerUnavailable) else None
        has_trade = has_holdings = loaded is not None and unavailable is None
        ready = credentials_present and has_trade

        summary_lines: list[str] = []
        probe = registry.resolve_health(broker_name) if has_trade else None
        if probe and credentials_present:
            probe_ready, broker_details, summary_lines = await probe(mock=context.mock_brokers)
            ready = ready and probe_ready
        summaries[broker_name] = summary_lines

        # Health reads configuration, not an engine, so `--mock-brokers`
        # reports every broker ready here rather than through the mock engine.
        if context.mock_brokers:
            missing_env_vars = []
            credentials_present = True
            ready = True
        if ready:
            ready_count += 1

        broker_health.append(
            {
                "broker": broker_name,
                "ready": ready,
                "credentials_present": credentials_present,
                "missing_env_vars": missing_env_vars,
                "has_trade": has_trade,
                "has_holdings": has_holdings,
                "unavailable": unavailable,
                "details": broker_details,
            }
        )

    if context.output_format != "json":
        print("\nBroker Health")
        print("=" * 60)
        for item in broker_health:
            status = "READY" if item["ready"] else "NOT READY"
            print(f"- {item['broker']}: {status}")
            if item["unavailable"]:
                print(f"  {item['unavailable']}")
            if item["missing_env_vars"]:
                print(f"  missing credentials: {', '.join(item['missing_env_vars'])}")
            for line in summaries.get(item["broker"], []):
                print(f"  {line}")
        print("=" * 60)
        print(f"Ready brokers: {ready_count}/{len(broker_health)}")

    exit_code = ExitCode.SUCCESS if ready_count > 0 else ExitCode.CONFIG_CREDENTIAL_MISSING
    return exit_code, {
        "mock": context.mock_brokers,
        "health": broker_health,
        "ready_brokers": ready_count,
        "total_brokers": len(broker_health),
    }
