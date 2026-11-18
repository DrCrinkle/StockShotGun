"""Where StockShotGun's state lives on disk, resolved in one place.

Every path is anchored to the project root, never to the process working
directory: a cwd-relative path lets wherever a command happens to be launched
from decide which live ledger, token cache or audit log it touches.
Importing this module loads ``.env`` into the environment.
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = PROJECT_ROOT / ".env"
TOKENS_DIR = PROJECT_ROOT / "tokens"
LOGS_DIR = PROJECT_ROOT / "logs"
DEFAULT_STORE_PATH = LOGS_DIR / "automation.sqlite3"

load_dotenv(ENV_FILE)


def _anchored(raw: str) -> Path:
    path = Path(raw).expanduser()
    return path if path.is_absolute() else PROJECT_ROOT / path


def store_path() -> str:
    """The SQLite file holding the RSA ledger, recap automation and signals.

    `SSG_DB_PATH` wins when set and MUST be absolute: it is how an MCP launch
    names its live database explicitly, so a relative or unexpanded value is
    refused rather than guessed at.
    """
    raw = os.getenv("SSG_DB_PATH")
    if raw is None or not raw.strip():
        return str(DEFAULT_STORE_PATH)
    path = raw.strip()
    if path.startswith("${") and path.endswith("}"):
        # An MCP manifest that declares env as {"SSG_DB_PATH": "${SSG_DB_PATH}"}
        # passes the placeholder through verbatim when the variable is unset.
        raise ValueError(
            f"SSG_DB_PATH is an unexpanded placeholder ({path!r}) — the variable "
            "was not set in the launching environment. Export an absolute path, "
            "or drop the passthrough and let the process inherit it."
        )
    if not os.path.isabs(path):
        raise ValueError(
            f"SSG_DB_PATH must be an absolute path, got {path!r} — a relative "
            "store path lets the working directory choose which live database "
            "is written"
        )
    return path


def state_dir() -> Path:
    """Proposals database + tamper-evident audit log (`SSG_STATE_DIR`)."""
    return _anchored(os.getenv("SSG_STATE_DIR", str(LOGS_DIR)))


def mcp_log_dir() -> Path:
    """Per-day structured tool-call logs (`SSG_MCP_LOG_DIR`)."""
    return _anchored(os.getenv("SSG_MCP_LOG_DIR", str(LOGS_DIR)))


def env_number(name: str, default: float | int) -> float | int:
    """A numeric setting: unset, blank or malformed falls back to `default`,
    and the result has `default`'s type."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return type(default)(raw)
    except ValueError:
        return default
