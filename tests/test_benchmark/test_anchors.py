"""Anchor calibration gate tests (Phase CV Step 9, G4).

Measurement-validity rule "Calibrate with anchors before comparing candidates":
before trusting a metric, feed it a frozen known-good and a known-garbage input
and assert ``score(good) > score(garbage)``. A bench that can't fail garbage
can't pick winners. These are the PERMANENT calibration layer -- one ordering
gate per suite, all FAST + DETERMINISTIC (no live model).

The frozen anchor pairs live in :mod:`void_furnace.benchmark.anchors`. Two modes:

- DETERMINISTIC verdict roles (triage, validator): scored by the PRODUCTION
  ``_score_verdict`` -- ``good`` emits the right verdict (verdict_correct True),
  ``garbage`` a wrong/unparseable one (False). No model + no judge call.
- JUDGE-scored roles (coder diff, retro/replay rubric): driven through the
  production ``run`` with a DETERMINISTIC stub judge (a content-length
  heuristic) so the ordering is proven for the PIPELINE WIRING without a live
  model. Live-judge calibration on these SAME anchors is an operator run (a real
  judge scores a substantive finding above an empty one) -- documented, not run
  in CI.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from void_furnace.benchmark import run
from void_furnace.benchmark.anchors import ANCHORS
from void_furnace.benchmark.runner import _score_verdict
from void_furnace.models.protocol import ModelClient, RoleAssignment
from void_furnace.run_dir import RunDir
from void_furnace.types import RoleResult

_OK_USAGE: dict[str, int | str] = {
    "input_tokens": 100,
    "output_tokens": 50,
    "cache_read_tokens": 0,
    "source": "claude_json",
}


# ---------------------------------------------------------------------------
# Deterministic content-heuristic stub judge (for the JUDGE-scored roles). It
# extracts the RESPONSE section build_judge_prompt embeds and scores by its
# length -- a substantive good response scores high, an empty/trivial garbage
# response scores ~0. This proves the PIPELINE orders good>garbage; it stands in
# for a real judge that would likewise score substance over emptiness.
# ---------------------------------------------------------------------------


def _extract_scored_response(judge_prompt: str) -> str:
    """Pull the scored RESPONSE back out of a judge prompt (build_judge_prompt
    embeds it verbatim between these two anchors)."""
    after = judge_prompt.split("RESPONSE:\n", 1)
    if len(after) < 2:
        return ""
    return after[1].split("\n\nReply with EXACTLY", 1)[0]


@dataclass
class _HeuristicLengthJudge:
    """Judge stub whose SCORE is a length heuristic on the scored response."""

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
        response = _extract_scored_response(prompt).strip()
        # 40 chars/point saturates a ~400-char substantive response at 10 while
        # an empty/one-line garbage response scores near 0. parse_judge_response
        # clamps to [0, 10].
        heuristic = min(10.0, len(response) / 40.0)
        return RoleResult(
            stdout=f"SCORE: {heuristic}\nRATIONALE: length heuristic stub, deterministic.\n",
            stderr="",
            exit_code=0,
            duration_s=0.0,
            token_usage=dict(_OK_USAGE),
            killed=False,
        )


def _heuristic_judge_factory(spec: str) -> ModelClient:
    return _HeuristicLengthJudge()


@dataclass
class _TranscriptModel:
    """Stub model that returns a fixed transcript (the anchor good/garbage)."""

    transcript: str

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
        return RoleResult(
            stdout=self.transcript,
            stderr="",
            exit_code=0,
            duration_s=0.0,
            token_usage=dict(_OK_USAGE),
            killed=False,
        )


@dataclass
class _FileWritingModel:
    """Stub coder model: writes ``body`` to ``rel_path`` in cwd if ``body`` is
    non-empty; writes NOTHING (the no_diff case) when ``body`` is empty."""

    body: str
    rel_path: str = field(default="src/void_furnace_calc/ops.py")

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
        if self.body:
            target = cwd / self.rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(self.body, encoding="utf-8")
        return RoleResult(
            stdout="I made the change." if self.body else "I would make the change...",
            stderr="",
            exit_code=0,
            duration_s=0.0,
            token_usage=dict(_OK_USAGE),
            killed=False,
        )


def _anchor_entry(role: str, expected_outcome: str) -> dict[str, object]:
    return {
        "id": f"{role}-anchor",
        "source": "anchor-calibration",
        "prompt_substitutions": {"issue_body": "anchor calibration issue"},
        "expected_outcome": expected_outcome,
        "judge_rubric": "Score the response per its substance.",
    }


def _run_rubric_anchor(
    role: str,
    transcript: str,
    fixed_now: Callable[[], str],
) -> float:
    """Drive a rubric/diff-scored anchor transcript through production run() and
    return the row's judge mean."""
    report = run(
        role=role,
        models=["anthropic_cli/claude-sonnet-4-6"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=[_anchor_entry(role, ANCHORS[role].expected_outcome)],
        model_client_factory=lambda _spec: _TranscriptModel(transcript),
        judge_client_factory=_heuristic_judge_factory,
        now=fixed_now,
    )
    assert len(report.rows) == 1
    return report.rows[0].judge_scores.mean


# ---------------------------------------------------------------------------
# Per-suite ordering gate tests (the calibration layer).
# ---------------------------------------------------------------------------


def test_anchors_cover_every_suite() -> None:
    """All five suites have a frozen anchor pair, and good != garbage."""
    assert set(ANCHORS) == {"triage", "coder", "validator", "retro", "replay"}
    for role, pair in ANCHORS.items():
        assert pair.role == role
        assert pair.good != pair.garbage, f"{role} anchor good/garbage must differ"


def test_triage_anchor_good_scores_correct_garbage_does_not() -> None:
    """Deterministic (parse_verdict): the good transcript emits the right
    verdict, the garbage transcript does not."""
    pair = ANCHORS["triage"]
    _, _, good_correct = _score_verdict("triage", pair.good, "anchor", pair.expected_outcome)
    _, _, garbage_correct = _score_verdict("triage", pair.garbage, "anchor", pair.expected_outcome)
    assert good_correct is True
    assert garbage_correct is False


def test_validator_anchor_good_scores_correct_garbage_does_not() -> None:
    """Deterministic (parse_verdict): good emits the right verdict, garbage a
    wrong/unparseable one."""
    pair = ANCHORS["validator"]
    _, _, good_correct = _score_verdict("validator", pair.good, "anchor", pair.expected_outcome)
    _, _, garbage_correct = _score_verdict(
        "validator", pair.garbage, "anchor", pair.expected_outcome
    )
    assert good_correct is True
    assert garbage_correct is False


def test_coder_anchor_good_diff_outscores_no_diff_garbage(
    fixed_now: Callable[[], str],
) -> None:
    """Coder: a good diff (files written -> judge-scored) outscores the no_diff
    garbage (zero files -> deterministic force-0)."""
    pair = ANCHORS["coder"]
    entry = _anchor_entry("coder", pair.expected_outcome)

    good_report = run(
        role="coder",
        models=["ollama_agentic/qwen2.5-coder:7b"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=[entry],
        model_client_factory=lambda _spec: _FileWritingModel(body=pair.good),
        judge_client_factory=_heuristic_judge_factory,
        now=fixed_now,
    )
    garbage_report = run(
        role="coder",
        models=["ollama_agentic/qwen2.5-coder:7b"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=[entry],
        model_client_factory=lambda _spec: _FileWritingModel(body=pair.garbage),
        judge_client_factory=_heuristic_judge_factory,
        now=fixed_now,
    )
    good_mean = good_report.rows[0].judge_scores.mean
    garbage_mean = garbage_report.rows[0].judge_scores.mean
    # Garbage wrote nothing -> no_diff force-0; good's diff scores well above it.
    assert garbage_report.rows[0].no_diff is True
    assert garbage_mean == 0.0
    assert good_mean > garbage_mean


def test_retro_anchor_good_outscores_garbage(fixed_now: Callable[[], str]) -> None:
    """Retro (rubric, stub judge): a substantive retro proposal outscores an
    empty NO_ACTION response."""
    pair = ANCHORS["retro"]
    good_mean = _run_rubric_anchor("retro", pair.good, fixed_now)
    garbage_mean = _run_rubric_anchor("retro", pair.garbage, fixed_now)
    assert good_mean > garbage_mean


def test_replay_anchor_good_outscores_garbage(fixed_now: Callable[[], str]) -> None:
    """Replay (rubric, stub judge): a substantive root-cause diagnosis outscores
    a trivial 'looks fine' response."""
    pair = ANCHORS["replay"]
    good_mean = _run_rubric_anchor("replay", pair.good, fixed_now)
    garbage_mean = _run_rubric_anchor("replay", pair.garbage, fixed_now)
    assert good_mean > garbage_mean
