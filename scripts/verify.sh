#!/usr/bin/env bash
set -euo pipefail

export PYTHON_DOTENV_DISABLED=1

echo "[verify] Checking shared order routing and refusal before broker dispatch"
uv run --python 3.14 python -m pytest -p no:cacheprovider -q tests/test_execution_layering.py \
    tests/test_order_submission.py::test_only_the_submission_flow_proposes_or_executes_orders \
    tests/agentic_tests/test_cli.py::test_static_no_direct_broker_sdk_calls_in_cli \
    tests/agentic_tests/test_broker_mcp_server.py::test_live_place_without_token_blocked_before_sdk

echo "[verify] Running MCP tests without broker network access"
if [[ $(uname -s) == Linux ]]; then
    # The namespace also covers child interpreters and native HTTP clients.
    command -v bwrap >/dev/null || { printf 'bubblewrap required for offline MCP tests\n' >&2; exit 1; }
    sandbox=$(mktemp -d)
    trap 'rmdir "$sandbox"' EXIT
    bwrap --unshare-net --die-with-parent --ro-bind / / --dev /dev --proc /proc \
        --tmpfs "$sandbox" --clearenv --setenv PATH "$PATH" --setenv HOME "$sandbox" \
        --setenv TMPDIR "$sandbox" --setenv PYTHON_DOTENV_DISABLED 1 --setenv PYTHONDONTWRITEBYTECODE 1 \
        --setenv SSG_STATE_DIR "$sandbox" --setenv SSG_MCP_LOG_DIR "$sandbox" \
        --setenv SSG_DB_PATH "$sandbox/mock.sqlite3" \
        .venv/bin/python -m pytest -p no:cacheprovider -q tests/agentic_tests
else
    printf 'The full MCP verification gate requires a Linux runner with network isolation.\n' >&2
    exit 1
fi

echo "[verify] Running static type checks"
uv run --python 3.14 mypy . --show-error-codes --pretty --ignore-missing-imports

echo "[verify] Running syntax compilation checks"
uv run --python 3.14 python -m py_compile stockshotgun src/main.py src/setup.py src/brokers/*.py src/tui/*.py

echo "[verify] Validating agent plugin manifests"
for manifest in plugin/plugin.json plugin/mcp.json plugin/.claude-plugin/plugin.json plugin/.mcp.json .claude-plugin/marketplace.json; do
    uv run --python 3.14 python -c "import json,sys; json.load(open(sys.argv[1]))" "$manifest"
done

echo "[verify] Running safe smoke tests"
uv run --python 3.14 python src/main.py --help >/dev/null 2>&1
uv run --python 3.14 python stockshotgun --help >/dev/null 2>&1

echo "[verify] OK"
