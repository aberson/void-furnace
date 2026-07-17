"""Guard: services/ MUST NOT import streamlit.

Catches accidental Streamlit coupling that would break unit tests
when run in the default `uv sync` env (without `--extra ui`). The
services package is required to be importable without streamlit
installed; the AST scan below enforces that invariant.
"""

from __future__ import annotations

import ast
from pathlib import Path


def _services_dir() -> Path:
    """Resolve `src/void_furnace_ui/services/` relative to this test file."""
    here = Path(__file__).resolve()
    # tests/test_void_furnace_ui/test_no_streamlit_in_services.py
    # ascend twice to `<repo>/`.
    repo = here.parent.parent.parent
    return repo / "src" / "void_furnace_ui" / "services"


def test_services_dir_exists() -> None:
    """Sanity check: the directory we're about to scan actually exists."""
    services = _services_dir()
    assert services.is_dir(), f"expected services dir at {services}"
    # We expect at least 6 service modules + 1 _gh + 1 __init__.
    py_files = list(services.glob("*.py"))
    assert len(py_files) >= 7, f"expected >=7 .py files under {services}, got {py_files}"


def test_no_streamlit_imports_in_services() -> None:
    """AST-scan every `.py` in services/; assert no streamlit imports."""
    services = _services_dir()
    offenders: list[tuple[str, int, str]] = []

    for py_file in sorted(services.glob("*.py")):
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    name = alias.name.split(".")[0]
                    if name == "streamlit":
                        offenders.append((py_file.name, node.lineno, f"import {alias.name}"))
            elif isinstance(node, ast.ImportFrom):
                module = (node.module or "").split(".")[0]
                if module == "streamlit":
                    offenders.append((py_file.name, node.lineno, f"from {node.module} import ..."))

    assert offenders == [], f"services/ must not import streamlit; offenders: {offenders}"
