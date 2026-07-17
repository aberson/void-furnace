"""Harness versioning module (Phase M Step M5).

Snapshots of the void_furnace harness (prompts + models.toml + manifest)
live on disk under ``harness/<version>/``. A small text file
``harness/CURRENT`` points at the active version. The operator rolls
back via ``void_furnace harness checkout <version>``; the change takes
effect on the NEXT tick (per D12).

Public surface:

- :func:`current` -- read ``harness/CURRENT`` and load the snapshot it
  points at. Re-reads on EVERY call (no cache; checkout takes effect
  on next tick).
- :func:`load` -- load a specific version by name.
- :func:`resolve_assignment` -- resolve ``role`` to its
  :class:`RoleAssignment` from the active snapshot, falling back to the
  workflow's hardcoded constant (Phase OSS Step 12.5 model-routing
  wiring). This is the seam that lets ``models.toml`` actually drive
  per-role model selection on the live tick.
- :class:`HarnessSnapshot` -- frozen dataclass bundling prompts,
  per-role model assignments, and manifest fields for one version.

Catastrophe safety net: if ``harness/CURRENT`` is missing OR points at
a missing directory, :func:`current` logs a warning and falls back to
loading prompts from the bundled ``src/void_furnace/prompts/`` package
plus a synthesized all-anthropic single-critic ``models.toml`` in
memory. The bundled copies stay in ``src/void_furnace/prompts/``
exactly for this reason (D6 / R8 mitigation).
"""

from __future__ import annotations

from void_furnace.harness.loader import (
    FALLBACK_VERSION,
    HarnessSnapshot,
    compute_fingerprint,
    current,
    current_profile,
    load,
    resolve_assignment,
    resolve_validator_slots,
)
from void_furnace.harness.profile import (
    FactoryProfile,
    ProfileDriftError,
    assemble_profile,
    validate_profile,
)

__all__ = [
    "FALLBACK_VERSION",
    "FactoryProfile",
    "HarnessSnapshot",
    "ProfileDriftError",
    "assemble_profile",
    "compute_fingerprint",
    "current",
    "current_profile",
    "load",
    "resolve_assignment",
    "resolve_validator_slots",
    "validate_profile",
]
