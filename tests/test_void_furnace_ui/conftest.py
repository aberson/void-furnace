"""Test-suite-wide guards for the void_furnace_ui services.

The autouse fixture below blocks accidental real-gh calls in tests.
Every test SHOULD mock `subprocess.run` directly, but a mock-setup
regression could silently hit live `gh` and create real issues on
`void_furnace_calc`. With `GH_TOKEN=""` and `GH_HOSTS=os.devnull` the
real `gh` will fail-fast with an auth error instead of making a
spurious API write.

Scope: `tests/test_void_furnace_ui/` only. Other test packages don't
shell out to `gh`.

The fixture body is delegated to :func:`block_real_gh` so the parallel
``tests/ui/conftest.py`` (AppTest-driven integration tests) can apply
the same env scrub without byte-for-byte duplicating the body. Single
source of truth keeps the two conftests in sync.
"""

from __future__ import annotations

import os

import pytest


def block_real_gh(monkeypatch: pytest.MonkeyPatch) -> None:
    """Apply the env scrub that prevents real ``gh`` from being reached.

    Public helper (no leading underscore) so it's stable to import from
    sibling conftests. Inlined as the fixture body below AND in
    ``tests/ui/conftest.py``'s autouse fixture; the helper is the
    single source of truth for what the scrub does.
    """
    monkeypatch.setenv("GH_TOKEN", "")
    monkeypatch.setenv("GH_HOSTS", os.devnull)


@pytest.fixture(autouse=True)
def _block_real_gh(monkeypatch: pytest.MonkeyPatch) -> None:
    """Belt-and-suspenders next to per-test subprocess.run mocks."""
    block_real_gh(monkeypatch)
