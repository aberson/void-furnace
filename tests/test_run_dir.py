"""Unit tests for void_furnace.run_dir (H1 / master_plan.md:146-158).

Covers the RunDir API surface: init creates the canonical dirs +
meta.json shape; write_prompt / write_transcript / update_exit_codes /
finalize all behave as documented; and the no-overlap-with-cost.json
ownership boundary holds (RunDir methods never write cost.json).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from void_furnace import run_dir


def test_init_creates_canonical_layout(tmp_path: Path) -> None:
    """init() materializes the run-dir tree per master_plan.md:146-158."""
    runs = tmp_path / "runs"
    handle = run_dir.init(runs, "01HRUN_A", issue_number=42, role="triage")

    assert handle.path == runs / "01HRUN_A"
    assert handle.path.is_dir()
    assert (handle.path / "prompts").is_dir()
    assert (handle.path / "transcripts").is_dir()
    # meta.json populated with start-fields.
    meta = json.loads(handle.meta_path.read_text(encoding="utf-8"))
    assert meta["run_id"] == "01HRUN_A"
    assert meta["issue_number"] == 42
    assert meta["role"] == "triage"
    assert isinstance(meta["started_at"], str)
    # End-fields present but null/false sentinel.
    assert meta["ended_at"] is None
    assert meta["exit_code"] is None
    assert meta["killed"] is False
    assert meta["duration_s"] is None
    # V2 Phase A: iteration_id is always present on meta.json; default
    # `None` when init() was called without an enclosing iteration.
    assert "iteration_id" in meta
    assert meta["iteration_id"] is None


def test_init_persists_iteration_id_when_supplied(tmp_path: Path) -> None:
    """V2 Phase A: meta.json carries ``iteration_id`` as an int when
    init() was called from inside an open iteration."""
    runs = tmp_path / "runs"
    handle = run_dir.init(runs, "01HRUN_ITER", issue_number=42, role="triage", iteration_id=3)
    meta = json.loads(handle.meta_path.read_text(encoding="utf-8"))
    assert meta["iteration_id"] == 3


def test_init_is_idempotent_preserves_end_fields(tmp_path: Path) -> None:
    """Calling init() a second time keeps any prior finalize() fields."""
    runs = tmp_path / "runs"
    handle = run_dir.init(runs, "01HR_IDEMP", issue_number=7, role="coder")
    handle.finalize(exit_code=0, killed=False, duration_s=1.5)

    # Re-init: overwrite role but keep end-fields.
    handle2 = run_dir.init(runs, "01HR_IDEMP", issue_number=7, role="coder")
    meta = json.loads(handle2.meta_path.read_text(encoding="utf-8"))
    assert meta["exit_code"] == 0
    assert meta["killed"] is False
    assert meta["duration_s"] == 1.5
    assert meta["ended_at"] is not None  # set by prior finalize()


def test_write_prompt_persists_under_prompts_subdir(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    handle = run_dir.init(runs, "01HR_PRMT", issue_number=1, role="triage")
    handle.write_prompt("triage", "PROMPT-CONTENT-HERE")

    target = handle.path / "prompts" / "triage.txt"
    assert target.read_text(encoding="utf-8") == "PROMPT-CONTENT-HERE"


def test_write_transcript_concatenates_with_separator(tmp_path: Path) -> None:
    """Both stdout AND stderr land in transcripts/<role>.log with a
    clear separator marker between the two streams."""
    runs = tmp_path / "runs"
    handle = run_dir.init(runs, "01HR_TR", issue_number=1, role="triage")
    handle.write_transcript("triage", "stdout-content", "stderr-content")

    text = (handle.path / "transcripts" / "triage.log").read_text(encoding="utf-8")
    assert "stdout-content" in text
    assert "stderr-content" in text
    # Separator marker must appear AND in the right order.
    assert "STDERR" in text
    assert text.index("stdout-content") < text.index("stderr-content")


def test_write_transcript_handles_empty_streams(tmp_path: Path) -> None:
    """Empty stdout or stderr is allowed; the file is still written."""
    runs = tmp_path / "runs"
    handle = run_dir.init(runs, "01HR_EMPTY", issue_number=1, role="triage")
    handle.write_transcript("triage", "", "")
    text = (handle.path / "transcripts" / "triage.log").read_text(encoding="utf-8")
    # Separator is present even with empty content.
    assert "STDERR" in text


def test_update_exit_codes_is_atomic_merge(tmp_path: Path) -> None:
    """Two update_exit_codes() calls do NOT lose earlier keys; a third
    call with an existing key overwrites it (same code path)."""
    runs = tmp_path / "runs"
    handle = run_dir.init(runs, "01HR_EC", issue_number=1, role="validator")
    handle.update_exit_codes({"uv sync": 0})
    handle.update_exit_codes({"uv run pytest -q": 1})
    handle.update_exit_codes({"uv sync": 2})  # overwrite

    parsed = json.loads(handle.exit_codes_path.read_text(encoding="utf-8"))
    assert parsed == {"uv sync": 2, "uv run pytest -q": 1}


def test_finalize_sets_end_fields_and_preserves_start_fields(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    handle = run_dir.init(runs, "01HR_FIN", issue_number=9, role="coder")
    handle.finalize(
        ended_at="2026-05-13T12:00:00+00:00",
        exit_code=42,
        killed=True,
        duration_s=12.5,
    )
    meta = json.loads(handle.meta_path.read_text(encoding="utf-8"))
    # Start fields preserved.
    assert meta["run_id"] == "01HR_FIN"
    assert meta["issue_number"] == 9
    assert meta["role"] == "coder"
    # End fields populated.
    assert meta["ended_at"] == "2026-05-13T12:00:00+00:00"
    assert meta["exit_code"] == 42
    assert meta["killed"] is True
    assert meta["duration_s"] == 12.5


def test_update_meta_merges_without_clobbering_start_fields(tmp_path: Path) -> None:
    """``update_meta`` overlays caller keys (the coder's ``tick_start_sha`` /
    ``coder_no_diff`` forensic markers) while PRESERVING the start-fields
    written by ``init`` -- guards against a future overlay-vs-overwrite
    regression that would blank ``role`` / ``issue_number`` / ``started_at``.
    """
    runs = tmp_path / "runs"
    handle = run_dir.init(runs, "01HR_UM", issue_number=5, role="coder")
    handle.update_meta({"tick_start_sha": "abc"})

    meta = json.loads(handle.meta_path.read_text(encoding="utf-8"))
    # New key present.
    assert meta["tick_start_sha"] == "abc"
    # Start fields from init are preserved (not clobbered).
    assert meta["run_id"] == "01HR_UM"
    assert meta["issue_number"] == 5
    assert meta["role"] == "coder"
    assert isinstance(meta["started_at"], str) and meta["started_at"]

    # A second overlay keeps the earlier key AND the start fields.
    handle.update_meta({"coder_no_diff": True})
    meta2 = json.loads(handle.meta_path.read_text(encoding="utf-8"))
    assert meta2["tick_start_sha"] == "abc"
    assert meta2["coder_no_diff"] is True
    assert meta2["issue_number"] == 5
    assert meta2["role"] == "coder"


def test_finalize_defaults_ended_at_when_not_passed(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    handle = run_dir.init(runs, "01HR_FN2", issue_number=1, role="triage")
    handle.finalize(exit_code=0)
    meta = json.loads(handle.meta_path.read_text(encoding="utf-8"))
    assert isinstance(meta["ended_at"], str) and meta["ended_at"]


def test_run_dir_owns_only_its_files_no_cost_json(tmp_path: Path) -> None:
    """Ownership boundary: RunDir methods MUST NOT write cost.json.

    Exhaustive operational regression -- exercise every writer and
    confirm cost.json never appears in the run-dir tree.
    """
    runs = tmp_path / "runs"
    handle = run_dir.init(runs, "01HR_OWN", issue_number=1, role="triage")
    handle.write_prompt("triage", "p")
    handle.write_transcript("triage", "out", "err")
    handle.update_exit_codes({"triage": 0})
    handle.finalize(exit_code=0)

    contents = sorted(p.name for p in handle.path.iterdir())
    # Only the four RunDir-owned artifacts + the two subdirs.
    assert "cost.json" not in contents
    assert "meta.json" in contents
    assert "exit_codes.json" in contents
    assert "prompts" in contents
    assert "transcripts" in contents


def test_load_returns_handle_for_existing_dir(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    run_dir.init(runs, "01HR_LD", issue_number=1, role="triage")
    handle = run_dir.load(runs, "01HR_LD")
    assert handle is not None
    assert handle.run_id == "01HR_LD"


@pytest.mark.parametrize(
    "scenario",
    ["missing_dir", "bare_dir_no_meta"],
)
def test_missing_meta_returns_empty_or_none(tmp_path: Path, scenario: str) -> None:
    """The missing-meta contract: ``load`` returns None and ``read_meta``
    returns ``{}`` for any run_id whose meta.json does not exist.

    Collapses the missing-dir + bare-dir cases into one parametrized
    test of a single contract.
    """
    runs = tmp_path / "runs"
    if scenario == "bare_dir_no_meta":
        (runs / "01HR_BARE").mkdir(parents=True)
        run_id = "01HR_BARE"
    else:
        run_id = "01HR_MISSING"
    assert run_dir.load(runs, run_id) is None
    assert run_dir.read_meta(runs, run_id) == {}


def test_read_meta_returns_empty_dict_on_corrupt_json(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    (runs / "01HR_BAD").mkdir(parents=True)
    (runs / "01HR_BAD" / "meta.json").write_text("not valid json {{{", encoding="utf-8")
    assert run_dir.read_meta(runs, "01HR_BAD") == {}


def test_atomic_write_cleans_up_tmp_when_replace_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If ``os.replace`` raises mid-rename (ENOSPC, EPERM, etc.) the
    sidecar ``.tmp`` MUST be unlinked so it doesn't accumulate as
    orphan litter across the next recovery sweep.
    """
    runs = tmp_path / "runs"
    handle = run_dir.init(runs, "01HR_AT", issue_number=1, role="triage")
    # Sanity: nothing leftover from the init() writes.
    leftover_before = [p for p in handle.path.iterdir() if p.name.endswith(".tmp")]
    assert leftover_before == []

    real_replace = os.replace
    call_count = {"n": 0}

    def _fail_once(src: object, dst: object) -> None:
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise OSError("simulated ENOSPC")
        real_replace(src, dst)

    monkeypatch.setattr(run_dir.os, "replace", _fail_once)
    with pytest.raises(OSError, match="ENOSPC"):
        handle.finalize(exit_code=0)
    # The .tmp file MUST not linger after the failed replace.
    leftover_after = [p for p in handle.path.iterdir() if p.name.endswith(".tmp")]
    assert leftover_after == [], f"orphan tmp file(s): {leftover_after}"


@pytest.mark.parametrize("role", ["triage", "coder", "validator"])
def test_per_role_prompt_and_transcript_paths(tmp_path: Path, role: str) -> None:
    """All three workflow roles get distinct files under prompts/ and transcripts/."""
    runs = tmp_path / "runs"
    handle = run_dir.init(runs, f"01HR_{role}", issue_number=1, role=role)
    handle.write_prompt(role, f"prompt-for-{role}")
    handle.write_transcript(role, f"stdout-for-{role}", f"stderr-for-{role}")
    assert (handle.path / "prompts" / f"{role}.txt").read_text(encoding="utf-8") == (
        f"prompt-for-{role}"
    )
    assert f"stdout-for-{role}" in (handle.path / "transcripts" / f"{role}.log").read_text(
        encoding="utf-8"
    )
