"""Harness snapshot loader (Phase M Step M5).

Reads ``harness/<version>/`` from disk into an immutable
:class:`HarnessSnapshot`. ``current()`` re-reads ``harness/CURRENT`` on
every invocation -- per D12 ("checkout takes effect on next tick"), the
loader MUST NOT cache the active version across calls. Within one
:func:`current` call the loaded snapshot is internally consistent
(prompts + models + manifest read from disk in one pass).

Catastrophe safety net: if ``harness/CURRENT`` is missing OR points at
a missing directory, :func:`current` logs a warning and synthesizes a
fallback snapshot that reads prompts from the bundled
``src/void_furnace/prompts/`` package and ships an in-memory all-Claude
single-critic ``models.toml``. This is the R8 mitigation -- the
bundled prompt files stay alive exactly so a misconfigured ``CURRENT``
cannot brick the substrate.

Test override: set ``VF_HARNESS_DIR`` to point :func:`current` at a
non-default ``harness/`` directory (e.g. ``tmp_path``). Production
substrate sets nothing and falls back to ``VF_REPO_ROOT / "harness"``
(which defaults to ``/home/factory/void_furnace/harness`` per
``Config.from_env``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from void_furnace.models.config import (
    ModelsConfigError,
    _parse_models_toml_str,
    load_models_toml,
)
from void_furnace.models.protocol import RoleAssignment

if TYPE_CHECKING:
    # Import for annotations only -- a runtime import would form a cycle
    # (``harness.profile`` imports ``HarnessSnapshot`` from this module).
    from void_furnace.harness.profile import FactoryProfile

logger = logging.getLogger(__name__)

# Filename of the active-version pointer under the harness directory.
CURRENT_POINTER = "CURRENT"

# Sentinel ``version`` string of the catastrophe-fallback snapshot
# (see :func:`_fallback_snapshot`). Exposed so the Phase OSS Step 12.5
# model-routing resolver (:func:`resolve_assignment`) can recognise the
# R8 fallback and preserve the pre-M5 hardcoded behaviour byte-for-byte
# in that path (the fallback ``models.toml`` would otherwise re-route
# retro / the single validator slot to anthropic_cli).
FALLBACK_VERSION = "fallback"

# Roles that have a prompt file shipped under ``prompts/<role>.md``. The
# six role slots in ``models.toml`` are a superset (replay + the two
# validator slots reuse the critic prompt; retro reads its own prompt).
# Keeping this list explicit makes the byte-identity regression test in
# ``tests/test_harness/test_loader.py`` deterministic.
PROMPT_ROLES: tuple[str, ...] = ("coder", "critic", "retro", "triage")

# Fallback models.toml content used when CURRENT is missing/broken. The
# shape matches single-critic mode (one ``validator`` slot, NOT the
# split _primary / _adversarial slots) so a catastrophe fallback never
# requires DeepSeek credentials.
_FALLBACK_MODELS_TOML = """
[roles.triage]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"

[roles.coder]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"

[roles.validator]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"

[roles.retro]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"

[roles.replay]
provider = "anthropic_cli"
model_id = "claude-sonnet-4-6"
"""


@dataclass(frozen=True, slots=True)
class HarnessSnapshot:
    """One harness version, loaded from disk into memory.

    Immutable: ``prompts`` and ``models`` are wrapped in
    :class:`types.MappingProxyType` so callers cannot mutate a shared
    snapshot. ``manifest`` is a plain ``dict[str, Any]`` for ergonomic
    JSON-ish read access but is intended to be read-only.

    ``slots=True`` matches the precedent in
    :class:`void_furnace.models.protocol.RoleAssignment`; the snapshot
    is re-instantiated on every ``current()`` call (every tick) so the
    per-instance dict-free layout helps both the memory footprint and
    attribute-access speed on the hot path.
    """

    version: str
    prompts: Mapping[str, str] = field(default_factory=dict)
    models: Mapping[str, RoleAssignment] = field(default_factory=dict)
    manifest: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # Wrap mappings so item assignment fails at the type level.
        # frozen=True only forbids attribute rebinding; without the
        # proxy a caller could still do snapshot.prompts["coder"] = "X".
        object.__setattr__(self, "prompts", MappingProxyType(dict(self.prompts)))
        object.__setattr__(self, "models", MappingProxyType(dict(self.models)))

    def prompt(self, role: str) -> str:
        """Return the prompt body for ``role``.

        Raises ``KeyError`` with a clear message if the role does not
        have a prompt in this snapshot -- callers (workflows/holdout)
        must request one of :data:`PROMPT_ROLES`.
        """
        try:
            return self.prompts[role]
        except KeyError as exc:
            raise KeyError(
                f"harness {self.version!r} has no prompt for role {role!r}; "
                f"available roles: {sorted(self.prompts.keys())}"
            ) from exc

    @property
    def profile(self) -> FactoryProfile:
        """Assemble this snapshot's :class:`~void_furnace.harness.profile.FactoryProfile`.

        Phase FP Step 3. The assembler is imported lazily (function body)
        because ``harness.profile`` imports :class:`HarnessSnapshot` from
        this module -- a module-level import here would be a cycle. Read-only
        and cheap; each access re-assembles from ``self``.
        """
        from void_furnace.harness.profile import assemble_profile

        return assemble_profile(self)


def harness_root() -> Path:
    """Return the absolute path to the ``harness/`` directory.

    Resolution order:

    1. ``VF_HARNESS_DIR`` env var (tests pass ``tmp_path / "harness"``).
    2. ``VF_REPO_ROOT`` env var + ``"harness"``.
    3. The compiled-in default ``/home/factory/void_furnace/harness``
       (matches ``Config.from_env`` so production substrate works
       without any env var set).
    """
    override = os.environ.get("VF_HARNESS_DIR")
    if override:
        return Path(override)
    repo_root = os.environ.get("VF_REPO_ROOT", "/home/factory/void_furnace")
    return Path(repo_root) / "harness"


def read_current_pointer(root: Path) -> str | None:
    """Return the version string from ``<root>/CURRENT`` or ``None``.

    Public so ``harness.cli.cmd_list`` can read the pointer to flag
    the current version in its output without reaching across modules
    into a private symbol.

    Lossy by design: returns ``None`` for BOTH "file absent" and "OSError
    on read". Callers that need to distinguish (e.g. compare's safety
    contract for restoring the pre-sweep pointer) MUST use
    :func:`read_current_pointer_strict`.
    """
    pointer = root / CURRENT_POINTER
    try:
        text = pointer.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text:
        return None
    return text


def read_current_pointer_strict(root: Path) -> str | None:
    """Return the CURRENT pointer value, distinguishing absence from IO error.

    Returns:
        - ``None`` ONLY when the pointer file does not exist on disk.
        - The stripped version string when the file exists and is
          non-empty.

    Raises:
        OSError: when the pointer file exists but cannot be read
            (permissions, transient FS error, etc.). The caller MUST NOT
            collapse this into ``None`` - doing so risks destroying the
            operator's CURRENT pointer when the surrounding code reacts
            to ``None`` by deleting the file.
        ValueError: when the pointer file exists but is empty after
            stripping. An empty CURRENT is a corrupted state the caller
            must surface, not silently treat as absent.

    Compare's sweep loop (Phase M Step M10) uses this so a transient
    read failure during pre-sweep snapshot cannot lead the ``finally``
    arm to unlink an existing pointer it merely failed to read.
    """
    pointer = root / CURRENT_POINTER
    try:
        text = pointer.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    # Any other OSError (PermissionError, transient FS error, etc.)
    # propagates -- callers MUST distinguish absence from read failure.
    stripped = text.strip()
    if not stripped:
        raise ValueError(
            f"harness CURRENT pointer at {pointer} exists but is empty; refusing to "
            f"treat as 'absent' (callers may unlink on None)"
        )
    return stripped


def atomic_write_text(path: Path, content: str) -> None:
    """Write ``content`` to ``path`` atomically via tempfile + os.replace.

    Mirrors the pattern in :func:`void_furnace.harness.lineage._atomic_write_json`
    but for plain text. The harness ``checkout`` subcommand uses this
    so a crash mid-write cannot leave ``CURRENT`` empty (which would
    trigger the catastrophe fallback unnecessarily).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=str(path.parent),
        prefix=path.name + ".",
        suffix=".tmp",
        delete=False,
    )
    tmp_path = Path(fh.name)
    try:
        with fh:
            fh.write(content)
        os.replace(str(tmp_path), str(path))
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def compute_fingerprint(prompts: Mapping[str, str], models_toml_bytes: bytes) -> dict[str, str]:
    """Compute the manifest ``fingerprint`` block for a harness snapshot.

    Produces three sha256 hex digests over deterministic byte streams:

      - ``role_set_hash``: sorted-alphabetical model role names (the
        keys of ``[roles.*]`` in ``models.toml``) joined by ``\\n``,
        utf-8 encoded.
      - ``prompts_hash``: prompt bodies concatenated in
        sorted-by-prompt-role order, utf-8 encoded byte-for-byte.
      - ``models_hash``: sha256 of ``models_toml_bytes`` as written to
        disk (the byte stream the loader will hash again on round-trip,
        so an editor-introduced trailing-newline difference shows up
        here on next ``harness show``).

    Determinism is load-bearing: future Phase N autoresearch compares
    fingerprints across forked harnesses to detect "identical prompts +
    models" semantic dupes. Dict-iteration-order leaks (Python 3.7+
    insertion order makes that surface easy to hit unintentionally) MUST
    NOT change the output -- sorted() before joining is the discipline.

    Hash inputs:

      - ``prompts`` is keyed by prompt role (``coder`` / ``critic`` /
        ``retro`` / ``triage``); the helper ignores ``models.toml`` role
        slots that don't have prompts (``replay``, the two ``validator_*``
        slots) for the ``prompts_hash`` computation because the prompts
        directory itself ships only the four files. For the
        ``role_set_hash`` we hash the MODEL role set (parsed from
        ``models_toml_bytes``) instead so the same prompts shared
        between a single-critic v0 and a dual-critic v1 still yield
        distinct ``role_set_hash`` values.

    Failure modes:

      - Malformed TOML in ``models_toml_bytes`` raises
        ``ConfigValidationError`` (propagated from
        ``_parse_models_toml_str``). Callers that don't want that path
        (e.g. fuzz tests with garbage input) catch the exception.
      - ``validate_env=False`` is passed through so the helper never
        requires DEEPSEEK_API_KEY / OPENROUTER_API_KEY at fingerprint
        compute time -- fingerprinting is a read-only operation.
    """
    role_names = sorted(prompts.keys())
    prompts_blob = "".join(prompts[r] for r in role_names).encode("utf-8")
    prompts_hash = hashlib.sha256(prompts_blob).hexdigest()

    model_assignments = _parse_models_toml_str(
        models_toml_bytes.decode("utf-8"), validate_env=False
    )
    model_roles = sorted(model_assignments.keys())
    role_set_hash = hashlib.sha256("\n".join(model_roles).encode("utf-8")).hexdigest()

    models_hash = hashlib.sha256(models_toml_bytes).hexdigest()

    return {
        "role_set_hash": role_set_hash,
        "prompts_hash": prompts_hash,
        "models_hash": models_hash,
    }


def _load_prompts(version_dir: Path) -> dict[str, str]:
    """Read every prompt under ``<version_dir>/prompts/`` keyed by stem.

    Reads files matching :data:`PROMPT_ROLES` exactly -- extra ``.md``
    files in the directory are ignored. Raises ``FileNotFoundError`` if
    any expected prompt is missing (the snapshot is incomplete).
    """
    prompts_dir = version_dir / "prompts"
    out: dict[str, str] = {}
    for role in PROMPT_ROLES:
        p = prompts_dir / f"{role}.md"
        try:
            out[role] = p.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            raise FileNotFoundError(
                f"harness snapshot at {version_dir} is missing prompt {p}"
            ) from exc
    return out


def _load_manifest(version_dir: Path) -> dict[str, Any]:
    """Parse ``<version_dir>/manifest.json`` into a dict.

    Returns an empty dict if the file is absent (defensive -- a snapshot
    without a manifest is degraded but still usable for prompt lookup).
    """
    manifest_path = version_dir / "manifest.json"
    if not manifest_path.is_file():
        return {}
    try:
        data: Any = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{manifest_path}: malformed JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{manifest_path}: top-level must be an object, got {type(data).__name__}")
    return data


def load(version: str) -> HarnessSnapshot:
    """Load ``harness/<version>/`` into a :class:`HarnessSnapshot`.

    Skips env-var validation on ``models.toml`` so inspection callers
    (``void_furnace harness list/show``, tests, the M5 fallback path)
    don't require every provider credential to be present. The tick
    path validates env vars at start-of-tick separately.

    Raises:
        FileNotFoundError: when the version directory is missing or
            doesn't contain the expected prompt files.
        ValueError: when ``manifest.json`` is malformed.
    """
    root = harness_root()
    version_dir = root / version
    if not version_dir.is_dir():
        raise FileNotFoundError(
            f"harness version {version!r} not found at {version_dir} -- "
            f"valid versions: {sorted(p.name for p in root.iterdir() if p.is_dir())}"
            if root.is_dir()
            else f"harness version {version!r} not found at {version_dir} "
            f"(harness root {root} does not exist)"
        )
    prompts = _load_prompts(version_dir)
    models_path = version_dir / "models.toml"
    models: dict[str, RoleAssignment]
    if models_path.is_file():
        # validate_env=False: inspection-friendly. The tick path runs a
        # separate validation pass when it consumes the snapshot.
        models = load_models_toml(models_path, validate_env=False)
    else:
        models = {}
    manifest = _load_manifest(version_dir)
    snapshot = HarnessSnapshot(version=version, prompts=prompts, models=models, manifest=manifest)
    # Consistency guard (Phase FP Step 4): a declared ``profile`` block that
    # mis-describes the harness raises ProfileDriftError (a ValueError) here.
    # ``current()`` catches ValueError and degrades to the R8 fallback, so a
    # drifted harness on the tick fails SAFE; ``harness show`` / tests see the
    # raise directly. Lazy import breaks the loader<->profile cycle.
    from void_furnace.harness.profile import assemble_profile, validate_profile

    validate_profile(assemble_profile(snapshot), snapshot)
    return snapshot


def _fallback_snapshot() -> HarnessSnapshot:
    """Build the catastrophe-safety-net snapshot.

    Loads prompts from the bundled ``src/void_furnace/prompts/`` package
    via ``importlib.resources`` (the M5-pre prompt-loading path) and
    synthesizes an all-Claude single-critic ``models.toml`` in memory.
    Single-critic mode uses ``validator`` (NOT
    ``validator_primary``/``validator_adversarial``) so the fallback
    never needs a DeepSeek key.

    Per R8: the bundled prompts stay alive on disk exactly so a
    misconfigured ``CURRENT`` cannot brick the substrate.
    """
    prompts: dict[str, str] = {}
    for role in PROMPT_ROLES:
        prompts[role] = (
            resources.files("void_furnace.prompts")
            .joinpath(f"{role}.md")
            .read_text(encoding="utf-8")
        )
    # Parse the in-memory TOML through the in-memory helper so the
    # catastrophe-safety-net path itself never touches disk: under
    # disk-full, the fallback must still synthesize a snapshot or R8's
    # bundled-prompts guarantee is moot. validate_env=False keeps the
    # fallback usable even when CLAUDE_CODE_OAUTH_TOKEN is unset (which
    # would itself be a fatal config error -- the fallback is here to
    # let read-only commands still run).
    models = _parse_models_toml_str(_FALLBACK_MODELS_TOML, validate_env=False)
    manifest = {
        "version": FALLBACK_VERSION,
        "parent": None,
        "harness_origin": "fallback",
        "note": "synthesized in-memory; CURRENT was missing or unreadable",
    }
    return HarnessSnapshot(
        version=FALLBACK_VERSION, prompts=prompts, models=models, manifest=manifest
    )


def current() -> HarnessSnapshot:
    """Read ``harness/CURRENT`` and load the snapshot it names.

    Per D12: re-reads CURRENT on EVERY call so a ``checkout`` between
    ticks takes effect on the next tick without process restart. There
    is no in-memory cache.

    Falls back to :func:`_fallback_snapshot` when CURRENT is missing,
    empty, or points at a directory that doesn't exist on disk; logs a
    WARNING in each case so the substrate operator can see the
    degraded state in journalctl.
    """
    root = harness_root()
    version = read_current_pointer(root)
    if version is None:
        logger.warning(
            "harness.current.fallback pointer_missing root=%s",
            root,
        )
        return _fallback_snapshot()
    version_dir = root / version
    if not version_dir.is_dir():
        logger.warning(
            "harness.current.fallback pointer_target_missing root=%s version=%s",
            root,
            version,
        )
        return _fallback_snapshot()
    try:
        return load(version)
    except (FileNotFoundError, ValueError, ModelsConfigError) as exc:
        # ``ModelsConfigError`` (its ``ConfigValidationError`` subclass in
        # particular) is raised by ``load_models_toml`` on a malformed or
        # hand-edited ``models.toml`` -- syntax error, unknown provider, a
        # validator slot-mix. It subclasses ``RuntimeError``, NOT
        # ``ValueError``, so without it here a bad checked-out config would
        # propagate out of ``current()`` and crash the tick instead of
        # degrading to the R8 fallback snapshot (the catastrophe-safety
        # contract). Fail safe like a missing/absent CURRENT.
        logger.warning(
            "harness.current.fallback load_failed root=%s version=%s error=%s",
            root,
            version,
            exc,
        )
        return _fallback_snapshot()


def current_profile() -> FactoryProfile:
    """Assemble the active harness's :class:`FactoryProfile` (Phase FP Step 3).

    Convenience for ``current().profile``. Re-reads ``harness/CURRENT`` on every
    call (per D12, via :func:`current`), so a ``checkout`` between ticks changes
    which profile this returns without a process restart. Read-only.
    """
    return current().profile


def resolve_assignment(role: str, fallback: RoleAssignment) -> RoleAssignment:
    """Resolve ``role`` to its :class:`RoleAssignment` from the active harness.

    Phase OSS Step 12.5 ("M5 model-routing wiring"). Before this, every
    role workflow HARDCODED its provider and ``current()`` was consumed
    only for prompts (``.prompt(role)``) -- so a ``models.toml`` (v2/v3)
    that reassigned roles to open models was **inert**: ``harness
    checkout v3`` moved the prompts but not the model selection, and the
    Step 13 soak silently ran every role on the hardcoded ``anthropic_cli``
    (OAuth unset -> "Not logged in" -> all seeds escalated). This is the
    seam that makes ``models.toml`` actually drive model selection on the
    live tick.

    Resolution order:

      1. Read the active snapshot via :func:`current` (re-reads
         ``harness/CURRENT`` on every call, per D12 -- a ``checkout``
         takes effect on the next tick without restart).
      2. If the snapshot is the R8 catastrophe fallback
         (``version == FALLBACK_VERSION``), return ``fallback`` -- the
         workflow's hardcoded constant -- UNCONDITIONALLY. The
         synthesized ``_FALLBACK_MODELS_TOML`` assigns retro (and the
         single ``validator`` slot) to ``anthropic_cli``, but the live
         workflows historically ran retro on ``ollama`` and the validator
         in split mode; honoring the fallback snapshot's rows would
         silently CHANGE the catastrophe path. Returning the constant
         keeps a broken/absent ``CURRENT`` byte-identical to the pre-M5
         behaviour -- the explicit Step 12.5 contract.
      3. Otherwise return ``snapshot.profile.role_assignments.get(role,
         fallback)``: the assembled :class:`FactoryProfile`'s per-role
         assignment (the **dispatch authority**, Phase FP Step 7) when the
         slot is present, else the constant. ``role_assignments`` IS
         ``dict(snapshot.models)`` (full assignments, ``params`` intact), so
         reading it is byte-identical to the pre-Step-7
         ``snapshot.models.get(role, fallback)`` -- Step 7 flips the *source*
         to the profile without changing the resolved value.

    ``fallback`` is the workflow's module-level constant (e.g.
    ``triage._TRIAGE_ASSIGNMENT``). Keeping it as the fallback is what
    makes ``CURRENT=v1`` / OAuth production byte-identical until an
    operator runs ``harness checkout v3``: ``harness/v1/models.toml``
    already matches the constants role-for-role (verified by
    ``tests/test_harness/test_m5_resolver.py``). The ``anthropic_cli``
    adapter ignores ``assignment.params``, so v1's coder ``params``
    (absent from the constant) make no behavioural difference.
    """
    snapshot = current()
    if snapshot.version == FALLBACK_VERSION:
        return fallback
    resolved = snapshot.profile.role_assignments.get(role, fallback)
    if (resolved.provider, resolved.model_id) != (fallback.provider, fallback.model_id):
        # Soak observability: when the active harness actually OVERRIDES
        # the workflow default (e.g. v3 routes triage -> ollama), emit one
        # INFO line per role-tick so journalctl shows which provider/model
        # the tick is really using. Under v1 every role resolves to its
        # constant, so this never fires (no per-tick log spam in prod).
        logger.info(
            "harness.model_resolved role=%s provider=%s model_id=%s harness_version=%s "
            "default=%s/%s",
            role,
            resolved.provider,
            resolved.model_id,
            snapshot.version,
            fallback.provider,
            fallback.model_id,
        )
    return resolved


def resolve_validator_slots(
    primary_fallback: RoleAssignment,
    adversarial_fallback: RoleAssignment,
) -> tuple[RoleAssignment, RoleAssignment | None]:
    """Resolve the validator's ``(primary, adversarial)`` assignments, honoring
    a UNIFIED ``validator`` slot as single-critic mode.

    A ``models.toml`` may declare EITHER the split slots
    (``validator_primary`` + ``validator_adversarial`` -- the dual-critic
    default: v1/v3/v4) OR a single unified ``validator`` slot (single-critic).
    The unified shape is what ``harness/v0/models.toml`` ships, and v0 is the
    documented all-Claude / DeepSeek-outage rollback (the
    ``MissingProviderCredential`` message + ``runbook.md`` both tell operators
    to ``harness checkout v0`` for "the all-Claude default").

    The M5 wiring (Step 12.5) only ever resolved the split slots, so
    ``harness checkout v0`` silently MISSED the unified ``validator`` slot:
    both ``resolve_assignment`` calls fell through to the hardcoded constants
    (anthropic_cli primary + **deepseek** adversarial), so the adversarial
    critic still dispatched to DeepSeek -- defeating the rollback in exactly
    the outage it exists for. This helper closes that gap.

    Returns ``(primary, None)`` for single-critic mode (a unified ``validator``
    slot present AND no ``validator_primary``); ``(primary, adversarial)``
    resolved per-slot otherwise (split slots, or the R8 fallback where both
    resolve to their constants). Delegates to :func:`resolve_assignment` for
    every slot so the soak-observability ``harness.model_resolved`` log line
    still fires on each path.

    Phase FP Step 7 (Phase 2 / profile-driven dispatch): the single-vs-split
    decision now reads the assembled :attr:`FactoryProfile.judge_panel` as the
    **dispatch authority**, replacing the inline ``models``-slot-shape inference.
    This is byte-identical for every LOADABLE config: the judge panel is
    ``STEP_PROVENANCE["validate"].candidate_roles`` (validator / validator_primary
    / validator_adversarial) ∩ ``snapshot.models``, and ``models/config.py``'s
    ``_validate_no_validator_slot_mix`` forbids the unified ``validator`` slot
    from coexisting with either split slot -- so a panel of exactly
    ``{"validator"}`` is equivalent to the old ``"validator" in models AND
    "validator_primary" not in models`` predicate. The R8 fallback keeps the
    hardcoded split path (its synthesized ``validator`` slot is NOT the dispatch
    authority -- the workflow constants are), unchanged from before.
    """
    snapshot = current()
    if snapshot.version == FALLBACK_VERSION:
        # R8 catastrophe: the fallback's synthesized models.toml is NOT
        # authoritative -- both slots resolve to the workflow constants. Keep the
        # pre-Step-7 split behaviour byte-for-byte.
        return (
            resolve_assignment("validator_primary", primary_fallback),
            resolve_assignment("validator_adversarial", adversarial_fallback),
        )
    panel_roles = {judge.role for judge in snapshot.profile.judge_panel}
    if panel_roles == {"validator"}:
        return resolve_assignment("validator", primary_fallback), None
    return (
        resolve_assignment("validator_primary", primary_fallback),
        resolve_assignment("validator_adversarial", adversarial_fallback),
    )
