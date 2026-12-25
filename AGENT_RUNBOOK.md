# Agent Runbook

This file is a fast path for automated agents working in this repository.

## Canonical Commands

- Install dependencies: `uv sync`
- Configure broker credentials: `uv run --python 3.14 python src/main.py setup`
- Show CLI help: `uv run --python 3.14 python src/main.py --help`
- Run full local validation: `./scripts/verify.sh`

## Safe Smoke Tests (No Orders)

Use these checks first. They should not place trades.

1. `uv run --python 3.14 python src/main.py --help`
2. `uv run --python 3.14 python stockshotgun --help`

## Validation Workflow

Always run this before reporting task completion:

1. `./scripts/verify.sh`
2. If verification fails, fix only issues related to your changes
3. Re-run `./scripts/verify.sh`

## Task Recipes

### Add a Broker

Follow "Adding a New Broker" in `CLAUDE.md`, then run `./scripts/verify.sh`.

### Change Order Execution Logic

1. Edit `src/orders/submission.py` (the submission flow) or `src/execution/engine.py` (propose and execute)
2. Keep concurrent execution behavior intact
3. Ensure CLI and TUI pathways still route through `submit_orders`
4. Run `./scripts/verify.sh`

### Change CLI/TUI Routing

1. Update `src/main.py` for argument and mode routing
2. Preserve no-arg -> TUI, arg-based -> CLI behavior
3. Run `uv run --python 3.14 python src/main.py --help`
4. Run `./scripts/verify.sh`

## Constraints and Safety

- Never commit `.env` or credential files
- Do not run buy/sell commands as smoke tests
- Prefer minimal changes over large refactors for bugfixes
- Follow existing async-first patterns in broker modules

## High-Signal File Map

- Entry point: `src/main.py`
- Setup wizard: `src/setup.py`
- Order submission: `src/orders/submission.py`
- Execution engine: `src/execution/engine.py`
- Broker interface and shared infra: `src/brokers/base.py`
- Broker session lifecycle: `src/brokers/session_manager.py`
- TUI app entry: `src/tui/app.py`
- Broker registry: `src/brokers/registry.py`
