"""Shared helpers for the Phase OSS Step 12.5 (M5 model-routing) tests.

Not a test module (no ``test_`` prefix -> pytest does not collect it).
Imported relatively by the per-role routing tests in this package
(``from ._m5_routing_helpers import ...``).

These helpers prove the M5 wire: each role workflow now resolves its
model via ``harness.resolve_assignment(role, <constant>)`` instead of
hardcoding it, so the active ``models.toml`` actually drives model
selection on the live tick. The routing tests monkeypatch
``harness.loader.current`` to a controlled snapshot and capture exactly
which :class:`RoleAssignment` the production caller passes to
``get_client``.

Why patch ``loader.current`` (not ``harness.current``): the resolver
(:func:`void_furnace.harness.loader.resolve_assignment`) looks up
``current`` in the *loader* module's globals, while a workflow's direct
prompt lookups call ``harness.current`` (a separate re-export binding).
Patching ``loader.current`` therefore isolates the resolver's snapshot
WITHOUT disturbing real prompt loading -- so ``run()`` still builds a
real prompt and only the model SELECTION is steered.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from void_furnace.harness import loader
from void_furnace.models.protocol import RoleAssignment
from void_furnace.run_dir import RunDir
from void_furnace.types import RoleResult


class CannedClient:
    """Stub :class:`~void_furnace.models.protocol.ModelClient`.

    Returns a fixed :class:`RoleResult` from ``invoke`` so a workflow's
    ``run()`` can proceed past the model call. The routing tests assert on
    the ASSIGNMENT the production caller resolved, not on model output.
    """

    def __init__(self, provider: str, result: RoleResult) -> None:
        self.provider = provider
        self._result = result

    def invoke(
        self,
        role: str,
        prompt: str,
        *,
        assignment: RoleAssignment,
        cwd: Path,
        timeout_s: int,
        run_dir: RunDir | None = None,
        claude_bin: str | None = None,
    ) -> RoleResult:
        return self._result


def make_capturing_get_client(captured: list[RoleAssignment], result: RoleResult) -> Any:
    """Return a ``get_client``-shaped callable that records each assignment.

    Every call appends ``assignment`` to ``captured`` and returns a
    :class:`CannedClient` yielding ``result``. Monkeypatch a workflow
    module's ``get_client`` with this to capture exactly which assignment
    the production caller resolved and dispatched on.
    """

    def _get_client(assignment: RoleAssignment) -> CannedClient:
        captured.append(assignment)
        return CannedClient(assignment.provider, result)

    return _get_client


def patch_resolver_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    models: dict[str, RoleAssignment],
    *,
    version: str = "vtest-m5",
) -> loader.HarnessSnapshot:
    """Patch ``loader.current`` so ``resolve_assignment`` sees ``models``.

    Patches ONLY the loader-internal ``current`` the resolver calls; the
    workflow's direct ``harness.current()`` prompt lookups use the
    separate ``harness.current`` re-export and keep loading real prompts.
    ``version`` must NOT equal :data:`loader.FALLBACK_VERSION` -- otherwise
    the resolver's catastrophe guard would short-circuit to the constant
    instead of reading ``models``.
    """
    assert version != loader.FALLBACK_VERSION, "use patch_fallback_snapshot for the R8 path"
    snap = loader.HarnessSnapshot(version=version, prompts={}, models=models)
    monkeypatch.setattr(loader, "current", lambda: snap)
    return snap


def patch_fallback_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch ``loader.current`` to return the R8 catastrophe-fallback snapshot.

    Used by the fallback-through-the-production-caller tests: the resolver
    must return the workflow's hardcoded constant (NOT the synthesized
    fallback ``models.toml`` row, which assigns retro / the single
    validator slot to anthropic_cli) so a broken ``CURRENT`` stays
    byte-identical to the pre-M5 behaviour.
    """
    monkeypatch.setattr(loader, "current", loader._fallback_snapshot)
