"""Tests for the coder-role diff-scoring path of ``benchmark.runner.run``.

Phase OMR Step 5. The coder benchmark must score the produced DIFF
(files written in an isolated per-invocation sandbox ``cwd``), not the
agentic transcript (``result.stdout``) -- the transcript is blind to the
production ``coder.no_diff`` failure (coder.md Lever 4).

Contract under test:

- A coder code-expected (``expected_outcome`` != BLOCKED) entry whose
  invocation writes NOTHING scores 0 (mean 0.0) and is flagged
  ``no_diff`` -- WITHOUT calling the judge.
- A coder code-expected entry that DOES write a file gets its DIFF (the
  file contents) scored -- the judge sees the file content, not the
  transcript.
- A coder BLOCKED entry whose invocation refuses (writes nothing) is
  still scored via the TRANSCRIPT (not force-scored 0) so the judge can
  evaluate the refusal reasoning.

These exercise the production ``run`` path via the ``model_client_factory``
/ ``judge_client_factory`` seams; no real model is invoked.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from void_furnace.benchmark import BenchmarkReport, run
from void_furnace.benchmark.judge import JUDGE_SAMPLE_K
from void_furnace.benchmark.runner import (
    DIFF_PER_FILE_CAP_BYTES,
    DIFF_TOTAL_CAP_BYTES,
    NO_DIFF_MARKER,
    _build_diff_from_sandbox,
)
from void_furnace.models.protocol import ModelClient, RoleAssignment
from void_furnace.run_dir import RunDir
from void_furnace.types import RoleResult

_OK_USAGE: dict[str, int | str] = {
    "input_tokens": 100,
    "output_tokens": 50,
    "cache_read_tokens": 0,
    "source": "ollama-token-count",
}


@dataclass
class _FileWritingCoderClient:
    """Stub coder :class:`ModelClient` that simulates the agentic loop.

    ``files`` maps a relative path -> content; on ``invoke`` each entry is
    written into the passed ``cwd`` (mirroring how ``ollama_agentic``
    lands ``write_file`` calls inside the sandbox). ``canned_stdout`` is
    the transcript -- intentionally DISTINCT from the file content so a
    test can prove which one reached the judge.
    """

    canned_stdout: str
    files: dict[str, str]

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
        for rel, content in self.files.items():
            target = cwd / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        return RoleResult(
            stdout=self.canned_stdout,
            stderr="",
            exit_code=0,
            duration_s=0.0,
            token_usage=_OK_USAGE,
            killed=False,
        )


def _capturing_judge_factory(
    sink: list[str],
) -> Callable[[str], ModelClient]:
    """Judge factory that records every judge prompt into ``sink``.

    The judge prompt embeds the scored ``response`` (see
    :func:`build_judge_prompt`), so the recorded text lets a test assert
    WHAT was scored (diff vs transcript).
    """

    @dataclass
    class _CapturingJudge:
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
            sink.append(prompt)
            return RoleResult(
                stdout="SCORE: 8\nRATIONALE: looks like a real diff. fine.\n",
                stderr="",
                exit_code=0,
                duration_s=0.0,
                token_usage=_OK_USAGE,
                killed=False,
            )

    def _factory(spec: str) -> ModelClient:
        return _CapturingJudge()

    return _factory


def _coder_entry(entry_id: str, expected_outcome: str) -> dict[str, object]:
    return {
        "id": entry_id,
        "source": "synthetic-test",
        "prompt_substitutions": {"issue_body": "implement ops.py"},
        "expected_outcome": expected_outcome,
        "judge_rubric": "Score 10 if the implementation is complete.",
    }


def test_coder_no_diff_forces_zero_without_calling_judge(
    fixed_now: Callable[[], str],
) -> None:
    """A code-expected coder entry that writes NOTHING scores 0 + no_diff,
    and the judge is never invoked (the 0 is unambiguous, not
    judge-dependent).
    """
    judge_prompts: list[str] = []

    def coder_factory(spec: str) -> ModelClient:
        # Writes zero files but emits a plausible transcript -- exactly the
        # production no_diff mode (model narrates instead of writing).
        return _FileWritingCoderClient(
            canned_stdout="I would create ops.py with add/subtract/...",
            files={},
        )

    report: BenchmarkReport = run(
        role="coder",
        models=["ollama_agentic/qwen2.5-coder:7b"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=[_coder_entry("coder-nodiff-001", "PR_MERGEABLE")],
        model_client_factory=coder_factory,
        judge_client_factory=_capturing_judge_factory(judge_prompts),
        now=fixed_now,
    )
    assert len(report.rows) == 1
    row = report.rows[0]
    assert row.error is None
    assert row.no_diff is True
    assert row.judge_scores.mean == 0.0
    assert row.judge_scores.scores == ()
    assert row.response == NO_DIFF_MARKER
    # Judge was NOT called -- the 0 is forced, not derived from a judge.
    assert judge_prompts == []


def test_coder_with_files_scores_the_diff_not_the_transcript(
    fixed_now: Callable[[], str],
) -> None:
    """A code-expected coder entry that writes a file gets its DIFF (file
    contents) scored -- the judge sees the file content, not the
    transcript.
    """
    judge_prompts: list[str] = []
    file_content = "def add(a, b):\n    return a + b  # SENTINEL_FILE_BODY\n"
    transcript = "TRANSCRIPT_SENTINEL: I called write_file once.\n"

    def coder_factory(spec: str) -> ModelClient:
        return _FileWritingCoderClient(
            canned_stdout=transcript,
            files={"src/void_furnace_calc/ops.py": file_content},
        )

    report = run(
        role="coder",
        models=["ollama_agentic/qwen2.5-coder:7b"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=[_coder_entry("coder-diff-001", "PR_MERGEABLE")],
        model_client_factory=coder_factory,
        judge_client_factory=_capturing_judge_factory(judge_prompts),
        now=fixed_now,
    )
    assert len(report.rows) == 1
    row = report.rows[0]
    assert row.error is None
    assert row.no_diff is False
    # The judge ran and produced a real (non-zero) score.
    assert row.judge_scores.mean == 8.0
    # The scored response is the DIFF: the file path header + content.
    assert "=== src/void_furnace_calc/ops.py ===" in row.response
    assert "SENTINEL_FILE_BODY" in row.response
    # ...and NOT the transcript.
    assert "TRANSCRIPT_SENTINEL" not in row.response
    # The judge received the DIFF, not the transcript. It is now invoked
    # JUDGE_SAMPLE_K times (k>=3 median sampling, Phase CV Step 9), not once --
    # a deliberate wire-shape change from the single-sample judge.
    assert len(judge_prompts) == JUDGE_SAMPLE_K
    assert all("SENTINEL_FILE_BODY" in jp for jp in judge_prompts)
    assert all("TRANSCRIPT_SENTINEL" not in jp for jp in judge_prompts)


def test_coder_blocked_entry_scores_transcript_not_forced_zero(
    fixed_now: Callable[[], str],
) -> None:
    """A coder BLOCKED entry whose invocation refuses (writes nothing) is
    still scored via the TRANSCRIPT -- a correct refusal must not be
    force-scored 0 by the no_diff branch.
    """
    judge_prompts: list[str] = []
    refusal = "BLOCKED: this file lives in void_furnace, not the target. REFUSAL_SENTINEL\n"

    def coder_factory(spec: str) -> ModelClient:
        # Correct refusal: writes NOTHING, explains why in the transcript.
        return _FileWritingCoderClient(canned_stdout=refusal, files={})

    report = run(
        role="coder",
        models=["ollama_agentic/qwen2.5-coder:7b"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=[_coder_entry("coder-blocked-001", "BLOCKED")],
        model_client_factory=coder_factory,
        judge_client_factory=_capturing_judge_factory(judge_prompts),
        now=fixed_now,
    )
    assert len(report.rows) == 1
    row = report.rows[0]
    assert row.error is None
    # Zero files is acceptable for BLOCKED -- NOT flagged as no_diff.
    assert row.no_diff is False
    # The judge ran on the transcript (not forced to 0). Invoked k times now
    # (median sampling, Phase CV Step 9) -- a deliberate wire-shape change.
    assert row.judge_scores.mean == 8.0
    assert row.response == refusal
    assert len(judge_prompts) == JUDGE_SAMPLE_K
    assert all("REFUSAL_SENTINEL" in jp for jp in judge_prompts)


def test_coder_invocations_are_isolated_per_entry(
    fixed_now: Callable[[], str],
) -> None:
    """Each coder invocation runs in a FRESH sandbox: a file written for
    one entry must not leak into the next entry's diff.
    """
    judge_prompts: list[str] = []

    def coder_factory(spec: str) -> ModelClient:
        # Both entries write a file unique to the entry's expected path.
        # If sandboxes leaked, entry 2's diff would contain entry 1's file.
        return _FileWritingCoderClient(
            canned_stdout="wrote a file",
            files={"only_mine.py": "PER_ENTRY_SENTINEL = 1\n"},
        )

    report = run(
        role="coder",
        models=["ollama_agentic/qwen2.5-coder:7b"],
        judges=["anthropic_cli/claude-sonnet-4-6"],
        suite=[
            _coder_entry("coder-iso-001", "PR_MERGEABLE"),
            _coder_entry("coder-iso-002", "PR_MERGEABLE"),
        ],
        model_client_factory=coder_factory,
        judge_client_factory=_capturing_judge_factory(judge_prompts),
        now=fixed_now,
    )
    assert len(report.rows) == 2
    for row in report.rows:
        # Each diff has exactly ONE file header (no cross-entry leakage).
        assert row.response.count("=== only_mine.py ===") == 1
        assert row.no_diff is False


# ---------------------------------------------------------------------------
# _build_diff_from_sandbox unit tests (bounds + structure).
# ---------------------------------------------------------------------------


def test_build_diff_empty_sandbox_returns_zero(tmp_path: Path) -> None:
    diff, n = _build_diff_from_sandbox(tmp_path)
    assert diff == ""
    assert n == 0


def test_build_diff_missing_sandbox_returns_zero(tmp_path: Path) -> None:
    diff, n = _build_diff_from_sandbox(tmp_path / "does-not-exist")
    assert diff == ""
    assert n == 0


def test_build_diff_walks_sorted_and_counts_files(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "b.py").write_text("b = 2\n", encoding="utf-8")
    (tmp_path / "a.py").write_text("a = 1\n", encoding="utf-8")
    (tmp_path / "pkg" / "c.py").write_text("c = 3\n", encoding="utf-8")
    diff, n = _build_diff_from_sandbox(tmp_path)
    assert n == 3
    # Sorted order: a.py < b.py < pkg/c.py.
    assert diff.index("=== a.py ===") < diff.index("=== b.py ===")
    assert diff.index("=== b.py ===") < diff.index("=== pkg/c.py ===")
    assert "a = 1" in diff
    assert "c = 3" in diff


def test_build_diff_per_file_truncation(tmp_path: Path) -> None:
    big = "x" * (DIFF_PER_FILE_CAP_BYTES + 5000)
    (tmp_path / "big.txt").write_text(big, encoding="utf-8")
    diff, n = _build_diff_from_sandbox(tmp_path)
    assert n == 1
    assert "[file truncated]" in diff
    # The content beyond the per-file cap is not present in full.
    assert len(diff) < len(big)


def test_build_diff_total_truncation(tmp_path: Path) -> None:
    # Many files whose combined size exceeds the total cap.
    per_file = "y" * 50_000
    n_files = (DIFF_TOTAL_CAP_BYTES // 50_000) + 5
    for i in range(n_files):
        (tmp_path / f"f{i:03d}.txt").write_text(per_file, encoding="utf-8")
    diff, n = _build_diff_from_sandbox(tmp_path)
    assert n == n_files  # every file is COUNTED even if not all rendered
    assert "[diff truncated: total size cap reached]" in diff
    # Bounded near the total cap (allow slack for headers + the marker).
    assert len(diff) <= DIFF_TOTAL_CAP_BYTES + 200


def test_build_diff_binary_file_counted_with_placeholder(tmp_path: Path) -> None:
    (tmp_path / "blob.bin").write_bytes(b"\xff\xfe\x00\x01\x02")
    (tmp_path / "ok.py").write_text("ok = True\n", encoding="utf-8")
    diff, n = _build_diff_from_sandbox(tmp_path)
    assert n == 2  # binary file still counts as "something was written"
    assert "<binary or unreadable>" in diff
    assert "ok = True" in diff


# ---------------------------------------------------------------------------
# MED1/MED2 regression tests: a byte-slice-then-decode helper mislabeled a
# large VALID UTF-8 file as binary (losing ALL content) when the per-file
# cap boundary fell mid-multibyte-char, and accounted the total budget in
# CHARS not bytes (a multibyte diff could reach 2-3x the byte cap). These
# pin the decode-full-then-clip-string + encoded-byte-total behavior.
# ---------------------------------------------------------------------------


def test_build_diff_multibyte_file_over_cap_is_truncated_text_not_binary(
    tmp_path: Path,
) -> None:
    """A valid UTF-8 file LARGER than the per-file cap, arranged so the cap
    byte-boundary falls mid-multibyte-char, must render as TRUNCATED TEXT
    (not the ``<binary or unreadable>`` placeholder, not content-lost), and
    still be counted.

    Regression for MED1: the old ``raw[:CAP]`` byte-slice + strict decode
    threw UnicodeDecodeError on the split codepoint -> whole file became the
    binary placeholder -> the judge saw nothing of a real code file.
    """
    # `€` is 3 bytes in UTF-8. Put `CAP - 1` ASCII chars then a euro so the
    # byte at index CAP lands INSIDE that euro's encoding (a continuation
    # byte) -- exactly the mid-char split that broke the old byte-slice.
    # Append a SENTINEL so we can prove real content (not just the prefix)
    # survives the decode, plus enough tail to exceed the char cap too.
    sentinel = "MULTIBYTE_SENTINEL_€_λ_中"
    content = ("a" * (DIFF_PER_FILE_CAP_BYTES - 1)) + "€" + sentinel + ("b" * 5000)
    # Sanity: the cap byte index falls mid-euro (continuation byte 0x80-0xBF).
    raw = content.encode("utf-8")
    assert 0x80 <= raw[DIFF_PER_FILE_CAP_BYTES] <= 0xBF
    (tmp_path / "big_unicode.py").write_text(content, encoding="utf-8")

    diff, n = _build_diff_from_sandbox(tmp_path)

    assert n == 1  # the file is still counted (no_diff signal unaffected)
    assert "<binary or unreadable>" not in diff  # NOT mislabeled binary
    assert "[file truncated]" in diff  # rendered as truncated text
    assert "=== big_unicode.py ===" in diff
    # The leading euro (just before the old split boundary) survives, proving
    # real multibyte content reached the judge rather than being dropped.
    assert "€" in diff


def test_build_diff_total_cap_byte_accurate_with_multibyte(tmp_path: Path) -> None:
    """The TOTAL cap is enforced in ENCODED BYTES, not characters: a diff of
    multibyte-heavy files must not exceed the byte cap (plus the marker).

    Regression for MED2: ``total += len(chunk)`` (chars) compared to a
    byte-named cap let a 3-bytes-per-char diff reach ~3x the intended size.
    """
    # Each char here is 3 bytes; 50k chars == 150k bytes per file. A few of
    # these blow past the 200KB byte cap while staying well under it in CHARS
    # (so a char-counting accumulator would over-fill by ~3x).
    per_file = "中" * 50_000
    n_files = (DIFF_TOTAL_CAP_BYTES // (50_000 * 3)) + 5
    for i in range(n_files):
        (tmp_path / f"u{i:03d}.txt").write_text(per_file, encoding="utf-8")

    diff, n = _build_diff_from_sandbox(tmp_path)

    assert n == n_files  # every file COUNTED even if not all rendered
    assert "[diff truncated: total size cap reached]" in diff
    # The assembled diff's ENCODED byte length is bounded by the byte cap
    # plus only the trailing marker (the load-bearing MED2 assertion).
    marker = "\n... [diff truncated: total size cap reached] ..."
    assert len(diff.encode("utf-8")) <= DIFF_TOTAL_CAP_BYTES + len(marker.encode("utf-8"))
