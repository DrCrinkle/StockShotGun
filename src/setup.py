"""Interactive credential setup (`./stockshotgun setup`).

Each broker is offered in registry order: its own guided flow when its spec
names one (`BrokerSpec.setup`), otherwise a prompt per credential. Values
are written into .env in place, so settings this wizard does not own survive.
"""

import io
import os

from dotenv import dotenv_values, set_key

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


def _env_text(value: str) -> str | None:
    """`value` as .env must spell it to be read back unchanged: bare when that
    works, else single-quoted. None when neither does (a `${NAME}` in it is
    expanded on every read)."""
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    for text in (value, f"'{escaped}'"):
        # The second line catches a value that would run on into its neighbour.
        read = dotenv_values(stream=io.StringIO(f"VALUE={text}\nNEXT='x'\n"))
        if read == {"VALUE": value, "NEXT": "x"}:
            return text
    return None


def _save(name: str, value: str) -> bool:
    """Write `name` to .env, or leave the file as it was and return False when
    the value would not read back unchanged or another line would load
    differently (an unclosed quote elsewhere can swallow a quoted value)."""
    text = _env_text(value)
    if text is None:
        return False
    settings.ENV_FILE.touch(mode=0o600)
    original = settings.ENV_FILE.read_bytes()
    before = dotenv_values(settings.ENV_FILE, interpolate=False)
    set_key(settings.ENV_FILE, name, text, quote_mode="never")
    if dotenv_values(settings.ENV_FILE, interpolate=False) == {**before, name: value}:
        return True
    settings.ENV_FILE.write_bytes(original)
    return False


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
                value = input(f"New {spec.name} {prompt} (or ENTER to keep existing): ")
            else:
                value = input(f"{spec.name} {prompt}: ")
            if value:
                os.environ[cred.env] = value

    print(f"{'-' * 5} Saving credentials to .env {'-' * 5}")
    # Update keys in place so settings this wizard does not own (HEADLESS,
    # SSG_*, per-broker extras) survive the save.
    unsaved = []
    for spec in registry.all_specs():
        for cred in spec.credentials:
            value = os.getenv(cred.env)
            if value and not _save(cred.env, value):
                unsaved.append(cred.env)
    print("Credentials saved to .env")
    for name in unsaved:
        print(f"⚠️  {name} was not saved: .env would not read it back unchanged, or an "
              "unclosed quote in .env blocks it. The file was left as it was.")

    print("\nValidating final configuration...")
    ready = [
        s.name for s in registry.all_specs()
        if not s.missing_credentials() and not any(c.env in unsaved for c in s.credentials)
    ]
    if ready:
        print(f"✅ Configuration complete! Services ready: {', '.join(ready)}")
    else:
        print("⚠️  No services are fully configured. Please check your .env file.")
