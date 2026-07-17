"""Shared fixtures for Phase B3 Streamlit integration tests.

These tests drive the live Streamlit page modules via the in-process
``streamlit.testing.v1.AppTest`` harness rather than a browser-driven
Playwright runner. Rationale documented in the per-test module
docstrings -- short version: AppTest is the recommended Streamlit-
native test surface, lower-friction than spinning a real port +
chromium, and adequate for asserting widget-state transitions plus
JSONL ledger writes.

``gh`` is blocked here the same way as ``tests/test_void_furnace_ui/
conftest.py`` does it -- in fact the env-scrub body is loaded from
that sibling conftest via :func:`block_real_gh` so the two conftests
can't drift. ``GH_TOKEN=""`` + ``GH_HOSTS=os.devnull`` causes a real
``gh`` binary to fail-fast on auth rather than making a spurious API
write if a per-test mock-setup regression were to slip the real
binary through.

The sibling conftest is loaded as a plain Python file by spec-based
import because ``tests/`` is not a regular Python package (no
``tests/__init__.py``), so plain ``import`` won't find it. The
spec-based load keeps a single source of truth for the scrub without
introducing an importable-package side effect.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

# Module-level import-skip: when running under the lean `uv sync` env
# without streamlit, importorskip raises Skipped and the whole file is
# excluded from the run. Cleaner than a per-test guard.
pytest.importorskip("streamlit")


def _load_block_real_gh() -> object:
    """Load the sibling conftest as a module and return its ``block_real_gh``.

    Spec-based import because ``tests/`` is not a package. Caching is
    handled by ``importlib`` -- the spec / module are recreated each
    pytest collection but the cost is negligible (one file read).
    """
    sibling = Path(__file__).resolve().parent.parent / "test_void_furnace_ui" / "conftest.py"
    spec = importlib.util.spec_from_file_location("_void_furnace_ui_conftest_shim", sibling)
    assert spec is not None and spec.loader is not None, sibling
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.block_real_gh  # type: ignore[attr-defined]


_block_real_gh_impl = _load_block_real_gh()


@pytest.fixture(autouse=True)
def _block_real_gh(monkeypatch: pytest.MonkeyPatch) -> None:
    """Belt-and-suspenders next to per-test subprocess.run mocks.

    Body delegated to the sibling ``tests/test_void_furnace_ui/
    conftest.py::block_real_gh`` so the env scrub has one source of
    truth.
    """
    _block_real_gh_impl(monkeypatch)
