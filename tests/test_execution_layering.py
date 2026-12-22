"""ADR 0006 — the neutral execution/ and enforcement/ modules must not import agentic/.

Step 2 moved the broker runtime (`in_process`), the broker contract (`ports`),
and observability (`telemetry`) into `execution/`. Step 7 relocated the
`ExecutionEngine` class body itself into `execution/engine.py`, completing the
import-direction flip (`agentic/` -> `execution/` -> `enforcement/`, never the
reverse). This test locks that win: if someone reintroduces an `import agentic`
into any of these modules, the wrong-direction dependency is caught here rather
than silently inverting the layering.

A second assertion sweeps every module under `enforcement/` for the same
violation — ADR 0006 step 6's full-package layering lock.
"""

from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1] / "src"
EXEC_DIR = ROOT / "execution"
ENFORCEMENT_DIR = ROOT / "enforcement"
_AGENTIC_IMPORT = re.compile(r"^\s*(?:from|import)\s+agentic\b", re.MULTILINE)


def _find_agentic_imports(path: pathlib.Path) -> list[str]:
    src = path.read_text(encoding="utf-8")
    offenders = []
    for m in _AGENTIC_IMPORT.finditer(src):
        line = src[m.start() : src.find("\n", m.start())].strip()
        offenders.append(f"{path.name}: {line}")
    return offenders


def _routing_misses(source: str, path: str) -> list[str]:
    """Require placement at the adapter boundary, after its explicit gate."""
    import ast
    from brokers import registry
    adapters = {s.trade.split(':')[-1] for s in registry.all_specs()}
    tree = ast.parse(source)
    missing = []
    for method in ast.walk(tree):
        if not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        calls = [n for n in ast.walk(method) if isinstance(n, ast.Call)]
        gates = [c.lineno for c in calls if ast.unparse(c.func) == 'self.core.gate_execute_leg']
        for call in calls:
            name = ast.unparse(call.func).split('.')[-1]
            if name in adapters or name in ('trade_fn', 'resolve_trade') or (
                name == 'trade' and len(call.args) + len(call.keywords) > 1
            ):
                if name == 'resolve_trade' and path == 'execution/in_process.py' and method.name == 'resolve_broker':
                    continue
                if not (path == 'execution/in_process.py' and method.name == 'place_at_broker'
                        and any(g < call.lineno for g in gates)):
                    missing.append(f'{path}:{call.lineno} {name}')
    return missing


def test_build_requires_shared_gate_for_order_dispatch():
    paths = [p for p in ROOT.rglob('*.py') if 'brokers' not in p.relative_to(ROOT).parts]
    assert not [item for p in paths for item in _routing_misses(p.read_text(), p.relative_to(ROOT).as_posix())]
    adapter = (EXEC_DIR / 'in_process.py').read_text()
    assert _routing_misses(adapter.replace('self.core.gate_execute_leg(', 'removed('), 'execution/in_process.py')
    for surface in ('cli', 'tui', 'agentic'):
        assert _routing_misses('async def send():\n    await broker.trade_fn()', f'{surface}/send.py')


def test_neutral_execution_modules_do_not_import_agentic():
    # Glob, not an allowlist (final-review M2): EVERY module under
    # execution/ — including files added after this test was written — must
    # stay agentic-free, or the layering silently inverts for the new file.
    paths = sorted(EXEC_DIR.glob("*.py"))
    assert paths, f"no modules found under {EXEC_DIR}"
    offenders: list[str] = []
    for path in paths:
        offenders.extend(_find_agentic_imports(path))
    assert offenders == [], f"execution/ must not import agentic/: {offenders}"


def test_enforcement_modules_do_not_import_agentic():
    offenders: list[str] = []
    for path in sorted(ENFORCEMENT_DIR.glob("*.py")):
        offenders.extend(_find_agentic_imports(path))
    assert offenders == [], f"enforcement/ must not import agentic/: {offenders}"


def _imports_of(directory: pathlib.Path, package: str) -> list[str]:
    pattern = re.compile(rf"^\s*(?:from|import)\s+{package}\b", re.MULTILINE)
    return [
        f"{path.name}: {m.group(0).strip()}"
        for path in sorted(directory.glob("*.py"))
        for m in pattern.finditer(path.read_text(encoding="utf-8"))
    ]


def test_the_tui_does_not_import_the_cli():
    # Both are surfaces over `orders`; neither depends on the other.
    assert _imports_of(ROOT / "tui", "cli") == []


def test_execution_does_not_import_the_rsa_domain():
    # The engine executes orders; the RSA tools sit on it in the router.
    assert _imports_of(EXEC_DIR, "rsa_domain") == []
