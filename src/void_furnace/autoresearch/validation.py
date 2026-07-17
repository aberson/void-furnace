"""Candidate-harness validation (Phase N Step N1).

Pre-flight check that a proposed harness directory is well-formed
BEFORE the autoresearch promotion gate spends real money running a
benchmark on it. Catches cheap defects (malformed manifest, missing
prompts, banned content in the critic prompt, KDD-2 holdout byte
identity regression) so the expensive benchmark step is reserved for
candidates that could plausibly ship.

Order of checks (cheap-to-expensive; early-exit at the first REJECT
except for the banlist scan, which collects every hit):

1. ``harness.load(<version>)`` succeeds against the candidate.
2. Each of the four prompt files is present and non-empty.
3. ``models.toml`` parses; every role's ``provider`` is one of
   ``anthropic_cli`` / ``deepseek`` / ``openrouter`` / ``ollama``.
4. The critic prompt contains both ``{issue_body}`` and ``{diff}``
   placeholders (the two slot tokens the holdout builder substitutes).
5. The critic prompt does NOT contain any banlist phrase (16 substrings
   spanning 5 categories of coder-artifact leakage).
6. ``tests/test_holdout.py`` re-runs green against the candidate harness.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from void_furnace.harness import loader
from void_furnace.models.protocol import KNOWN_PROVIDERS

# Providers allowed in a candidate's models.toml. DERIVED from
# ``void_furnace.models.protocol.KNOWN_PROVIDERS`` (the single source of
# truth, the ``Provider`` StrEnum) rather than hand-maintained -- the
# previous frozenset literal silently drifted when
# ``Provider.OLLAMA_AGENTIC`` (the Phase OSS open-coder provider) landed
# without updating it, which would have made a "switch coder to the open
# model" self-improvement candidate fail validation for referencing a
# provider the project DOES support. The set is the FULL known-provider
# mirror (not an intentionally-narrower allowlist), so deriving it keeps
# the two in lockstep with no semantic change. ``ollama_agentic`` is the
# Phase OSS open-coder provider and is now covered automatically.
_ALLOWED_PROVIDERS: frozenset[str] = frozenset(KNOWN_PROVIDERS)

# Placeholder tokens the holdout builder substitutes (see
# ``src/void_furnace/holdout.py``). A critic prompt missing either is
# broken on its face -- the holdout substitution would leave the
# literal token in the rendered prompt.
_REQUIRED_SLOTS: tuple[str, ...] = ("{issue_body}", "{diff}")

# Banlist of phrases that a critic prompt MUST NOT contain (lowercased
# substring match; case-insensitive). Each phrase names content the
# critic must never see by construction -- the KDD-2 holdout principle
# enforced at a different layer than ``build_critic_prompt``'s
# parameter list.
#
# Five categories, 16 phrases total (plan Phase N §5.1 step 5):
#   - coder transcript / rationale / explanation / thought
#   - planner notes / reasoning / intent
#   - summary of work / summary of changes / change summary /
#     pr description / pr body / commit message / self-review
#   - author's note / author note
_BANLIST: frozenset[str] = frozenset(
    {
        "coder transcript",
        "coder rationale",
        "coder explanation",
        "coder thought",
        "planner notes",
        "planner reasoning",
        "planner intent",
        "summary of work",
        "summary of changes",
        "change summary",
        "pr description",
        "pr body",
        "commit message",
        "self-review",
        "author's note",
        "author note",
    }
)

# Required prompt filenames under ``<candidate>/prompts/``. Mirrors
# ``loader.PROMPT_ROLES`` -- duplicated as an explicit tuple so the
# error messages here name the file (``coder.md``) rather than the
# role (``coder``).
_REQUIRED_PROMPT_FILES: tuple[str, ...] = (
    "coder.md",
    "critic.md",
    "retro.md",
    "triage.md",
)


@dataclass(frozen=True)
class ValidationVerdict:
    """Result of validating a candidate harness directory."""

    decision: Literal["PASS", "REJECT"]
    reason: str | None = None
    details: tuple[str, ...] = field(default_factory=tuple)


def _pass() -> ValidationVerdict:
    return ValidationVerdict(decision="PASS", reason=None, details=())


def _reject(reason: str, details: tuple[str, ...] = ()) -> ValidationVerdict:
    return ValidationVerdict(decision="REJECT", reason=reason, details=details)


def _check_harness_load(candidate_dir: Path) -> ValidationVerdict | None:
    """Run ``loader.load(<version>)`` against the candidate.

    Temporarily points ``VF_HARNESS_DIR`` at ``candidate_dir.parent``
    so the loader resolves the candidate as ``<parent>/<name>`` without
    any additional copying. Restores the previous env var value (or
    unsets it) afterwards.
    """
    parent = candidate_dir.parent
    version = candidate_dir.name
    previous = os.environ.get("VF_HARNESS_DIR")
    os.environ["VF_HARNESS_DIR"] = str(parent)
    try:
        loader.load(version)
    except Exception as exc:  # noqa: BLE001 -- any load failure is a REJECT
        return _reject(reason=f"harness.load failed: {exc}")
    finally:
        if previous is None:
            os.environ.pop("VF_HARNESS_DIR", None)
        else:
            os.environ["VF_HARNESS_DIR"] = previous
    return None


def _check_prompt_files(candidate_dir: Path) -> ValidationVerdict | None:
    """Verify each of the four prompt files exists and is non-empty."""
    prompts_dir = candidate_dir / "prompts"
    missing: list[str] = []
    empty: list[str] = []
    for filename in _REQUIRED_PROMPT_FILES:
        path = prompts_dir / filename
        if not path.is_file():
            missing.append(filename)
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            return _reject(reason=f"prompt file {filename} unreadable: {exc}")
        if not text.strip():
            empty.append(filename)
    if missing:
        return _reject(
            reason=f"missing prompt files: {', '.join(missing)}",
            details=tuple(missing),
        )
    if empty:
        return _reject(
            reason=f"empty prompt files: {', '.join(empty)}",
            details=tuple(empty),
        )
    return None


def _check_models_providers(candidate_dir: Path) -> ValidationVerdict | None:
    """Parse ``models.toml`` and assert each role's provider is allowed.

    Uses ``tomllib`` directly rather than the project's
    ``load_models_toml`` helper so this check is decoupled from env-var
    presence (the helper would raise on missing ``DEEPSEEK_API_KEY``
    even when validate_env=False is the caller's intent -- here we only
    care about the provider name).
    """
    import tomllib

    models_path = candidate_dir / "models.toml"
    if not models_path.is_file():
        return _reject(reason=f"missing models.toml at {models_path}")
    try:
        data = tomllib.loads(models_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        return _reject(reason=f"models.toml malformed TOML: {exc}")
    except OSError as exc:
        return _reject(reason=f"models.toml unreadable: {exc}")
    roles = data.get("roles")
    if not isinstance(roles, dict) or not roles:
        return _reject(reason="models.toml has no [roles.*] section")
    for role_name, block in roles.items():
        if not isinstance(block, dict):
            return _reject(reason=f"[roles.{role_name}] must be a table")
        provider = block.get("provider")
        if not isinstance(provider, str) or provider not in _ALLOWED_PROVIDERS:
            return _reject(reason=f"invalid provider: {provider!r} for role {role_name}")
    return None


def _check_critic_slots(candidate_dir: Path) -> ValidationVerdict | None:
    """Verify the critic prompt contains every required slot placeholder."""
    critic_path = candidate_dir / "prompts" / "critic.md"
    try:
        text = critic_path.read_text(encoding="utf-8")
    except OSError as exc:
        return _reject(reason=f"critic.md unreadable: {exc}")
    for slot in _REQUIRED_SLOTS:
        if slot not in text:
            return _reject(reason=f"critic prompt missing slot: {slot}")
    return None


def _baseline_critic_text(parent_version: str | None) -> str | None:
    """Read the parent harness's critic.md so its banlist hits are a baseline.

    The canonical v1 critic prompt's "you are NOT given" disclaimer
    legitimately mentions several banlist phrases ("coder transcript",
    "planner notes") as the held-out artifact inventory. A literal
    substring match would auto-reject v1 itself; treating the parent
    as a baseline means we only flag NEW occurrences the candidate
    introduces.

    Returns ``None`` when the parent isn't resolvable on disk (no
    baseline available -- callers fall back to absolute matching).
    """
    if parent_version is None:
        return None
    try:
        snapshot = loader.load(parent_version)
    except (FileNotFoundError, ValueError, OSError):
        return None
    try:
        return snapshot.prompt("critic")
    except KeyError:
        return None


def _check_critic_banlist(
    candidate_dir: Path, parent_version: str | None
) -> ValidationVerdict | None:
    """Scan the critic prompt for every banlist phrase (case-insensitive).

    Batch-collects every hit before returning so the operator sees the
    full set of leaks in one review pass rather than whack-a-mole.

    Baseline-relative: when ``parent_version`` resolves to an on-disk
    harness, any phrase that already appears in the parent's critic.md
    is excluded from the candidate's hit list -- those phrases are the
    canonical "you are NOT given" disclaimer inventory the v1 prompt
    ships with, and inheriting them isn't a regression. Only phrases
    the candidate INTRODUCES (relative to parent) count as leaks. When
    no parent is provided (or the parent isn't on disk), every banlist
    occurrence in the candidate counts.
    """
    critic_path = candidate_dir / "prompts" / "critic.md"
    try:
        text = critic_path.read_text(encoding="utf-8")
    except OSError as exc:
        return _reject(reason=f"critic.md unreadable: {exc}")
    lowered = text.lower()
    baseline_text = _baseline_critic_text(parent_version)
    baseline_lower = baseline_text.lower() if baseline_text is not None else ""
    hits = sorted(
        phrase for phrase in _BANLIST if phrase in lowered and phrase not in baseline_lower
    )
    if hits:
        return _reject(
            reason=f"banlist hits: {', '.join(hits)}",
            details=tuple(hits),
        )
    return None


def _holdout_test_path() -> Path:
    """Resolve the absolute path to ``tests/test_holdout.py`` in the repo.

    The validator is invoked from autoresearch code that lives at
    ``src/void_furnace/autoresearch/validation.py``; walk three
    parents up to reach the repo root, then descend into ``tests/``.
    """
    return Path(__file__).resolve().parents[3] / "tests" / "test_holdout.py"


def _check_holdout_byte_identity(candidate_dir: Path) -> ValidationVerdict | None:
    """Re-run ``tests/test_holdout.py`` with the candidate as the active harness.

    Stages the candidate into a temp ``harness/`` directory with a
    ``CURRENT`` pointer so ``harness.current()`` (called by the holdout
    builder) resolves to the candidate without disturbing the real
    on-disk harness tree. Runs pytest as a subprocess so the candidate's
    prompts are loaded in a clean interpreter (the in-process
    ``harness.current()`` would re-read CURRENT every call but the
    subprocess boundary is the cleanest isolation).
    """
    test_path = _holdout_test_path()
    if not test_path.is_file():
        return _reject(reason=f"holdout test not found at {test_path}")

    with tempfile.TemporaryDirectory(prefix="vf-validate-") as tmp:
        staging_root = Path(tmp) / "harness"
        staging_root.mkdir(parents=True, exist_ok=True)
        staged_version = "candidate"
        staged_dir = staging_root / staged_version
        shutil.copytree(candidate_dir, staged_dir)
        (staging_root / loader.CURRENT_POINTER).write_text(staged_version + "\n", encoding="utf-8")

        env = dict(os.environ)
        env["VF_HARNESS_DIR"] = str(staging_root)

        proc = subprocess.run(
            ["uv", "run", "pytest", "-q", str(test_path)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            return None

        combined = (proc.stdout or "") + (proc.stderr or "")
        tail_lines = combined.splitlines()[-20:]
        return _reject(
            reason="holdout byte-identity failed",
            details=tuple(tail_lines),
        )


def validate(candidate_dir: Path, *, parent_version: str | None = None) -> ValidationVerdict:
    """Validate a candidate harness directory.

    Runs the six checks in cheap-to-expensive order, returning the
    first REJECT (except for the banlist scan, which collects every
    hit before returning). ``parent_version``, when provided, names
    the on-disk parent harness whose critic prompt establishes the
    baseline banlist hits the candidate may inherit without
    triggering rejection (see :func:`_check_critic_banlist`).
    """
    structural_checks = (
        _check_harness_load,
        _check_prompt_files,
        _check_models_providers,
        _check_critic_slots,
    )
    for check in structural_checks:
        verdict = check(candidate_dir)
        if verdict is not None:
            return verdict

    banlist_verdict = _check_critic_banlist(candidate_dir, parent_version)
    if banlist_verdict is not None:
        return banlist_verdict

    holdout_verdict = _check_holdout_byte_identity(candidate_dir)
    if holdout_verdict is not None:
        return holdout_verdict

    return _pass()
