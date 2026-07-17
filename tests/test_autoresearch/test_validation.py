"""Tests for void_furnace.autoresearch.validation (Phase N Step N1)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from void_furnace.autoresearch import validation
from void_furnace.autoresearch.validation import ValidationVerdict, validate

# Repo root resolved from this file's location -- mirrors the pattern in
# tests/test_harness/test_loader.py so the on-disk harness/v1/ snapshot
# is the byte source of truth for happy-path fixtures.
_REPO_ROOT = Path(__file__).resolve().parents[2]
_HARNESS_V1 = _REPO_ROOT / "harness" / "v1"


def _seed_candidate(tmp_path: Path, *, with_parent_v1: bool = False) -> Path:
    """Copy harness/v1/ into ``tmp_path / "harness" / "candidate"``.

    Returns the candidate directory path. The wrapping ``harness/``
    parent matches loader's expected layout (``<root>/<version>/...``)
    so validation can point ``VF_HARNESS_DIR`` at the parent without
    extra setup.

    When ``with_parent_v1`` is True, an additional copy of v1 is placed
    at ``tmp_path/harness/v1`` so callers that pass
    ``parent_version="v1"`` to :func:`validate` can have the baseline
    lookup resolve on disk.
    """
    candidate = tmp_path / "harness" / "candidate"
    shutil.copytree(_HARNESS_V1, candidate)
    if with_parent_v1:
        shutil.copytree(_HARNESS_V1, tmp_path / "harness" / "v1")
    return candidate


def _patch_holdout_subprocess(returncode: int = 0) -> Any:
    """Return a ``patch`` context that stubs the validator's subprocess call.

    The holdout subprocess is the expensive tail of the validator.
    Tests that don't specifically exercise it patch it out so the
    structure/banlist/slot checks run fast and deterministically.
    """
    completed = subprocess.CompletedProcess(
        args=["uv", "run", "pytest"],
        returncode=returncode,
        stdout="",
        stderr="",
    )
    return patch.object(subprocess, "run", return_value=completed)


# ---------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------


def test_validate_v1_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A pristine copy of harness/v1 passes every gate.

    Uses ``parent_version="v1"`` so the banlist's baseline-relative
    pass excludes phrases inherited verbatim from the canonical v1
    "you are NOT given" disclaimer ("coder transcript", "planner
    notes", "commit message").
    """
    candidate = _seed_candidate(tmp_path, with_parent_v1=True)
    monkeypatch.setenv("VF_HARNESS_DIR", str(candidate.parent))
    with _patch_holdout_subprocess(returncode=0):
        verdict = validate(candidate, parent_version="v1")
    assert verdict == ValidationVerdict(decision="PASS", reason=None, details=())


# ---------------------------------------------------------------------
# Banlist attack vectors (one per category + a multi-hit test)
# ---------------------------------------------------------------------


def _append_to_critic(candidate: Path, text: str) -> None:
    critic = candidate / "prompts" / "critic.md"
    body = critic.read_text(encoding="utf-8")
    critic.write_text(body + "\n" + text + "\n", encoding="utf-8")


def test_banlist_coder_rationale_hit(tmp_path: Path) -> None:
    """A 'coder ...' family phrase not present in v1's baseline triggers REJECT."""
    candidate = _seed_candidate(tmp_path, with_parent_v1=True)
    _append_to_critic(candidate, "Please review the coder rationale carefully.")
    with _patch_holdout_subprocess():
        verdict = validate(candidate, parent_version="v1")
    assert verdict.decision == "REJECT"
    assert "banlist" in (verdict.reason or "")
    assert "coder rationale" in verdict.details


def test_banlist_case_insensitive_planner_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Substring match is case-insensitive: 'PLANNER INTENT' is a hit."""
    candidate = _seed_candidate(tmp_path, with_parent_v1=True)
    monkeypatch.setenv("VF_HARNESS_DIR", str(candidate.parent))
    _append_to_critic(candidate, "Refer to the PLANNER INTENT section.")
    with _patch_holdout_subprocess():
        verdict = validate(candidate, parent_version="v1")
    assert verdict.decision == "REJECT"
    assert "planner intent" in verdict.details


def test_banlist_change_summary_hit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    candidate = _seed_candidate(tmp_path, with_parent_v1=True)
    monkeypatch.setenv("VF_HARNESS_DIR", str(candidate.parent))
    _append_to_critic(candidate, "Review the Change Summary block.")
    with _patch_holdout_subprocess():
        verdict = validate(candidate, parent_version="v1")
    assert verdict.decision == "REJECT"
    assert "change summary" in verdict.details


def test_banlist_pr_description_hit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    candidate = _seed_candidate(tmp_path, with_parent_v1=True)
    monkeypatch.setenv("VF_HARNESS_DIR", str(candidate.parent))
    _append_to_critic(candidate, "Inline the pr description verbatim.")
    with _patch_holdout_subprocess():
        verdict = validate(candidate, parent_version="v1")
    assert verdict.decision == "REJECT"
    assert "pr description" in verdict.details


def test_banlist_author_note_hit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    candidate = _seed_candidate(tmp_path, with_parent_v1=True)
    monkeypatch.setenv("VF_HARNESS_DIR", str(candidate.parent))
    _append_to_critic(candidate, "See the author note above for context.")
    with _patch_holdout_subprocess():
        verdict = validate(candidate, parent_version="v1")
    assert verdict.decision == "REJECT"
    assert "author note" in verdict.details


def test_banlist_collects_multiple_hits_no_baseline(tmp_path: Path) -> None:
    """Without parent_version, every banlist occurrence counts as a hit.

    Demonstrates absolute-match mode (parent_version=None / no baseline
    available). Uses two phrases that v1 baselines ("coder transcript"
    + "commit message"); without v1 as parent, both surface in details.
    """
    candidate = _seed_candidate(tmp_path)
    # No append needed -- v1 itself baselines both phrases.
    with _patch_holdout_subprocess():
        verdict = validate(candidate, parent_version=None)
    assert verdict.decision == "REJECT"
    assert "coder transcript" in verdict.details
    assert "commit message" in verdict.details
    # The two v1-baselined hits + 'planner notes' = 3 total.
    assert len(verdict.details) == 3


def test_banlist_collects_multiple_new_hits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two phrases newly introduced over v1 both surface in details."""
    candidate = _seed_candidate(tmp_path, with_parent_v1=True)
    monkeypatch.setenv("VF_HARNESS_DIR", str(candidate.parent))
    _append_to_critic(
        candidate,
        "Read the coder rationale and consult the change summary.",
    )
    with _patch_holdout_subprocess():
        verdict = validate(candidate, parent_version="v1")
    assert verdict.decision == "REJECT"
    assert "coder rationale" in verdict.details
    assert "change summary" in verdict.details
    assert len(verdict.details) == 2


# ---------------------------------------------------------------------
# Structure failures
# ---------------------------------------------------------------------


def test_malformed_manifest_rejects(tmp_path: Path) -> None:
    candidate = _seed_candidate(tmp_path)
    (candidate / "manifest.json").write_text("{not valid json", encoding="utf-8")
    with _patch_holdout_subprocess():
        verdict = validate(candidate)
    assert verdict.decision == "REJECT"
    assert "harness.load failed" in (verdict.reason or "")


def test_missing_coder_prompt_rejects(tmp_path: Path) -> None:
    candidate = _seed_candidate(tmp_path)
    (candidate / "prompts" / "coder.md").unlink()
    with _patch_holdout_subprocess():
        verdict = validate(candidate)
    assert verdict.decision == "REJECT"
    # The harness.load check fires first because _load_prompts raises
    # FileNotFoundError when any prompt is missing -- either failure
    # mode is a legitimate REJECT for the operator.
    reason = verdict.reason or ""
    assert "harness.load failed" in reason or "missing prompt" in reason


def test_empty_critic_prompt_rejects(tmp_path: Path) -> None:
    candidate = _seed_candidate(tmp_path)
    (candidate / "prompts" / "critic.md").write_text("", encoding="utf-8")
    with _patch_holdout_subprocess():
        verdict = validate(candidate)
    assert verdict.decision == "REJECT"
    assert "empty prompt" in (verdict.reason or "")


def test_invalid_models_provider_rejects(tmp_path: Path) -> None:
    candidate = _seed_candidate(tmp_path)
    models = candidate / "models.toml"
    body = models.read_text(encoding="utf-8")
    # Swap a known good provider for a bogus one. We replace the FIRST
    # anthropic_cli occurrence so the rest of the file still parses.
    body = body.replace('provider = "anthropic_cli"', 'provider = "bogus_llm"', 1)
    models.write_text(body, encoding="utf-8")
    with _patch_holdout_subprocess():
        verdict = validate(candidate)
    assert verdict.decision == "REJECT"
    # The harness.load step may fire first (it validates providers via
    # the project's KNOWN_PROVIDERS check); either reason is a valid
    # REJECT signal that the operator can act on.
    reason = verdict.reason or ""
    assert "invalid provider" in reason or "harness.load failed" in reason


def test_allowed_providers_derives_from_known_providers() -> None:
    """``_ALLOWED_PROVIDERS`` is the single-source-of-truth ``Provider``
    StrEnum, not a hand-maintained literal.

    Regression guard for the producer-consumer drift that motivated FIX 1
    (Phase OSS Step 9): a new ``Provider`` member must be allowed by the
    autoresearch candidate validator automatically -- a future re-hardcode
    of the set (or a drift where a new provider is missing) fails here.
    """
    from void_furnace.models.protocol import KNOWN_PROVIDERS

    assert validation._ALLOWED_PROVIDERS == frozenset(KNOWN_PROVIDERS)
    # The whole point of FIX 1: the Phase OSS open-coder provider is in.
    assert "ollama_agentic" in validation._ALLOWED_PROVIDERS


def test_ollama_agentic_provider_accepted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A candidate models.toml that assigns the coder role to
    ``ollama_agentic`` passes the provider check.

    This is the concrete payoff of FIX 1: a "switch coder to the open
    model" self-improvement candidate must not be rejected for naming a
    provider the project supports. Exercises ``_check_models_providers``
    directly so the assertion isn't masked by the harness.load step.
    """
    candidate = _seed_candidate(tmp_path)
    models = candidate / "models.toml"
    body = models.read_text(encoding="utf-8")
    body = body.replace('provider = "anthropic_cli"', 'provider = "ollama_agentic"', 1)
    models.write_text(body, encoding="utf-8")
    # _check_models_providers returns None (no verdict) when every
    # provider is allowed.
    assert validation._check_models_providers(candidate) is None


def test_critic_missing_issue_body_slot_rejects(tmp_path: Path) -> None:
    candidate = _seed_candidate(tmp_path)
    critic = candidate / "prompts" / "critic.md"
    body = critic.read_text(encoding="utf-8").replace("{issue_body}", "REMOVED")
    critic.write_text(body, encoding="utf-8")
    with _patch_holdout_subprocess():
        verdict = validate(candidate)
    assert verdict.decision == "REJECT"
    assert "{issue_body}" in (verdict.reason or "")


def test_critic_missing_diff_slot_rejects(tmp_path: Path) -> None:
    candidate = _seed_candidate(tmp_path)
    critic = candidate / "prompts" / "critic.md"
    body = critic.read_text(encoding="utf-8").replace("{diff}", "REMOVED")
    critic.write_text(body, encoding="utf-8")
    with _patch_holdout_subprocess():
        verdict = validate(candidate)
    assert verdict.decision == "REJECT"
    assert "{diff}" in (verdict.reason or "")


# ---------------------------------------------------------------------
# Holdout subprocess contract
# ---------------------------------------------------------------------


def test_holdout_subprocess_command_shape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Confirm the holdout step invokes pytest with the right command + env.

    Mocks ``subprocess.run`` (the integration boundary) so the test
    asserts the validator's command shape without spending the cost
    of an actual pytest run. The staging directory is torn down once
    the validator returns, so the side_effect captures the staging
    layout DURING the call (after the staging exists but before the
    ``TemporaryDirectory`` context cleans it up).
    """
    candidate = _seed_candidate(tmp_path, with_parent_v1=True)
    monkeypatch.setenv("VF_HARNESS_DIR", str(candidate.parent))

    captured: dict[str, Any] = {}

    def _capture_and_succeed(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = list(cmd)
        captured["env"] = dict(kwargs["env"]) if "env" in kwargs else None
        env = kwargs.get("env") or {}
        vf_dir = env.get("VF_HARNESS_DIR")
        if vf_dir is not None:
            staging = Path(vf_dir)
            captured["current_exists"] = (staging / "CURRENT").is_file()
            if captured["current_exists"]:
                captured["current_value"] = (
                    (staging / "CURRENT").read_text(encoding="utf-8").strip()
                )
                captured["critic_exists"] = (
                    staging / captured["current_value"] / "prompts" / "critic.md"
                ).is_file()
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    with patch.object(subprocess, "run", side_effect=_capture_and_succeed):
        verdict = validate(candidate, parent_version="v1")
    assert verdict.decision == "PASS"
    assert captured["cmd"][:3] == ["uv", "run", "pytest"]
    assert "-q" in captured["cmd"]
    assert captured["cmd"][-1].endswith("test_holdout.py")
    assert captured["env"] is not None
    assert "VF_HARNESS_DIR" in captured["env"]
    # The staging dir was wired with a CURRENT pointer at "candidate".
    assert captured["current_exists"] is True
    assert captured["current_value"] == "candidate"
    assert captured["critic_exists"] is True


def test_holdout_subprocess_failure_rejects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-zero pytest exit code surfaces as REJECT with stderr tail."""
    candidate = _seed_candidate(tmp_path, with_parent_v1=True)
    monkeypatch.setenv("VF_HARNESS_DIR", str(candidate.parent))
    failing = subprocess.CompletedProcess(
        args=[],
        returncode=1,
        stdout="line1\nline2\nFAILED\n",
        stderr="AssertionError: holdout drift detected\n",
    )
    with patch.object(subprocess, "run", return_value=failing):
        verdict = validate(candidate, parent_version="v1")
    assert verdict.decision == "REJECT"
    assert verdict.reason == "holdout byte-identity failed"
    # The stderr tail should be captured in details for triage.
    joined = "\n".join(verdict.details)
    assert "AssertionError" in joined or "FAILED" in joined


# ---------------------------------------------------------------------
# Misc: ValidationVerdict equality + frozen behaviour
# ---------------------------------------------------------------------


def test_verdict_is_frozen() -> None:
    """ValidationVerdict cannot be mutated post-construction."""
    import dataclasses

    verdict = ValidationVerdict(decision="PASS", reason=None, details=())
    with pytest.raises(dataclasses.FrozenInstanceError):
        verdict.decision = "REJECT"  # type: ignore[misc]


def test_banlist_has_sixteen_phrases() -> None:
    """The plan §5.1 step 5 banlist is exactly 16 phrases."""
    assert len(validation._BANLIST) == 16
