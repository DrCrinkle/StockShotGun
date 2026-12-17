"""Interactive credential setup (`./stockshotgun setup`).

Each broker is offered in registry order: its own guided flow when its spec
names one (`BrokerSpec.setup`), otherwise a prompt per credential. Values
are written into .env in place, so settings this wizard does not own survive.
"""

import os

from dotenv import set_key

import settings
from brokers import registry


def _report_missing(spec: registry.BrokerSpec) -> bool:
    """Print what `spec` still lacks; True when its credentials are complete."""
    missing = spec.missing_credentials()
    if missing:
        labels = [c.label for c in spec.credentials if c.env in missing]
        print(f"⚠️  Warning: Missing {spec.name} credentials: {', '.join(labels)}")
    optional = [c.label for c in spec.credentials if not c.required and not os.getenv(c.env)]
    if optional:
        print(f"ℹ️  {spec.name}: optional credentials not set: {', '.join(optional)}")
    return not missing


def setup(broker_filter=None):
    """Run interactive credential setup.

    Args:
        broker_filter: Optional list of registered broker names to set up
                       (e.g. ["TastyTrade"]). If None, every broker is offered.
    """
    specs = [s for s in registry.all_specs() if not broker_filter or s.name in broker_filter]
    if broker_filter:
        print(f"Setting up credentials for: {', '.join(broker_filter)}")
    else:
        print("Setting up broker credentials, press ENTER to skip entry")

    print("Checking existing credentials...")
    existing_services = []
    for spec in specs:
        if _report_missing(spec):
            existing_services.append(spec.name)
            print(f"✓ {spec.name}: Credentials found")
        else:
            print(f"✗ {spec.name}: Credentials missing")

    skip_existing = False
    if existing_services:
        print(f"\nExisting credentials found for: {', '.join(existing_services)}")
        skip_existing = (
            input("Skip setup for existing services? (y/N): ").lower().startswith("y")
        )

    for spec in specs:
        if skip_existing and spec.name in existing_services:
            print(f"Skipping {spec.name} (credentials already exist)")
            continue

        guided = registry.resolve_setup(spec.name)
        if guided:
            guided()
            continue

        print(f"{'-' * 10}{spec.name}{'-' * 10}")
        for cred in spec.credentials:
            prompt = cred.label if cred.required else f"{cred.label} (optional)"
            existing_value = os.getenv(cred.env)
            if existing_value:
                print(f"{spec.name} {prompt}: [existing value hidden] (press ENTER to keep)")
                value = (
                    input(f"New {spec.name} {prompt} (or ENTER to keep existing): ")
                    or existing_value
                )
            else:
                value = input(f"{spec.name} {prompt}: ") or ""
            if value:
                os.environ[cred.env] = value

    print(f"{'-' * 5} Saving credentials to .env {'-' * 5}")
    # Update keys in place so settings this wizard does not own (HEADLESS,
    # SSG_*, per-broker extras) survive the save.
    for spec in registry.all_specs():
        for cred in spec.credentials:
            value = os.getenv(cred.env)
            if value:
                set_key(settings.ENV_FILE, cred.env, value, quote_mode="never")
    print("Credentials saved to .env")

    print("\nValidating final configuration...")
    ready = [s.name for s in registry.all_specs() if not s.missing_credentials()]
    if ready:
        print(f"✅ Configuration complete! Services ready: {', '.join(ready)}")
    else:
        print("⚠️  No services are fully configured. Please check your .env file.")
