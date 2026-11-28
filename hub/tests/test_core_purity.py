"""AD-1: core imports only the stdlib and core/ports.py (and its own modules)."""

import ast
import sys
from pathlib import Path

CORE = Path(__file__).resolve().parents[1] / "spielberg" / "core"
# Stdlib modules that would let the core do I/O or run servers. asyncio is allowed: the session
# model uses gather and Lock for concurrency only; all I/O still goes through core/ports.py.
FORBIDDEN_STDLIB = {
    "socket", "ssl", "selectors", "subprocess", "threading", "multiprocessing",
    "os", "io", "pathlib", "shutil", "tempfile", "http", "urllib", "logging", "signal", "time",
}


def test_core_has_no_io_or_third_party_imports():
    problems = []
    for path in CORE.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:  # relative: must stay inside core
                    if node.level != 1:
                        problems.append(f"{path.name}: relative import leaves core ({'.' * node.level}{node.module})")
                    continue
                names = [node.module or ""]
            else:
                continue
            for name in names:
                top = name.split(".")[0]
                if top == "__future__":
                    continue
                if top not in sys.stdlib_module_names:
                    problems.append(f"{path.name}: third-party import {name}")
                elif top in FORBIDDEN_STDLIB:
                    problems.append(f"{path.name}: I/O import {name}")
    assert not problems, problems
