"""Tests for void_furnace.workflows.validator.

Covers:
  - parse_verdict: PASS / NEEDS_FIX / REJECT, plus parse-fallback
    (-> NEEDS_FIX, NOT REJECT; reject is reserved for definitive
    rejection)
  - parse_gate_commands: extracts the 6 numbered gate lines from
    CLAUDE.md `## Gate commands` section
  - CI-pending gate (any check `pending`/`queued`/`in_progress`):
    no clone, no critic, returns CI_PENDING_NOOP
  - Idempotency on PR head SHA: existing validator comment for
    current head SHA -> ALREADY_VERDICT_NOOP, no work done
  - End-to-end PASS path: posts comment with marker, adds
    `factory:approved`, removes `factory:needs-review`
  - End-to-end NEEDS_FIX path
  - End-to-end REJECT path
  - UI-smoke-fail path: gate exits non-zero but the workflow keeps
    running and feeds the failed output to the critic; the critic
    emits NEEDS_FIX and the comment is posted normally
  - CI-flake retry conceptual path: pending CI on tick N, terminal
    CI on tick N+1 -> two `run` calls, first noop, second posts
    a verdict (we drive this by mutating the FakeGh between calls)
  - Subprocess-fail path: critic exits non-zero, comment posts
    NEEDS_FIX with subprocess-failure reason, label transitions apply
  - Holdout invariant: validator.run only ever calls
    `holdout.build_critic_prompt` with the six allowed kwargs --
    enforced via `inspect.signature` on holdout.build_critic_prompt
    PLUS a smoke check that no coder-artifact strings appear in the
    prompt
  - Marker idempotency helper: marker_for(sha) is greppable

`gh`, `runner`, `git`, and `subprocess_mod` are all injected via
kwargs on `validator.run`, so tests don't have to monkeypatch
module-level imports.
"""

from __future__ import annotations

import inspect
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from void_furnace import holdout, labels
from void_furnace.config import Config
from void_furnace.state import State
from void_furnace.types import RoleResult, ValidatorResult, Verdict
from void_furnace.workflows import validator

# ---------------------------------------------------------------------
# Helpers / stubs
# ---------------------------------------------------------------------


def _config(tmp_path: Path) -> Config:
    return Config(
        state_dir=tmp_path / "state",
        runs_dir=tmp_path / "runs",
        telemetry_dir=tmp_path / "telemetry",
        lock_dir=tmp_path / "lock",
        factory_repo="factory/repo",
        target_repo="target/repo",
        daily_budget_usd=10.0,
        claude_bin="/usr/bin/false",
    )


_GATE_CLAUDE_MD = """\
# CLAUDE.md

Some intro.

## Gate commands
1. `uv sync`
2. `uv run pytest -q`
3. `uv run ruff check .`
4. `uv run ruff format --check .`
5. `uv run mypy src`
6. `bash scripts/ui-smoke.sh`

## Style
- Python 3.12.
"""


def _governance_layout() -> dict[str, str]:
    return {
        "MISSION.md": "# Mission\nBuild a calculator.",
        "FACTORY_RULES.md": "# Rules\nHI-1: never destroy data.",
        "CLAUDE.md": _GATE_CLAUDE_MD,
    }


@dataclass
class FakeGh:
    """Minimal in-memory `gh` stub."""

    pr_views: dict[int, dict[str, Any]] = field(default_factory=dict)
    pr_comments: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    pr_checks: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    pr_diffs: dict[int, str] = field(default_factory=dict)
    issues: dict[int, dict[str, Any]] = field(default_factory=dict)
    label_ops: list[tuple[str, str, int, str]] = field(default_factory=list)
    comments_posted: list[tuple[str, int, str]] = field(default_factory=list)

    @classmethod
    def make(
        cls,
        *,
        pr_number: int = 50,
        head_sha: str = "deadbeefcafebabe1234567890abcdef12345678",
        issue_number: int = 42,
        issue_body: str = "Implement add(a, b) returning a+b.",
        diff: str = "diff --git a/src/calc/add.py ...",
        checks: list[dict[str, Any]] | None = None,
    ) -> FakeGh:
        gh = cls()
        gh.pr_views[pr_number] = {
            "number": pr_number,
            "headRefOid": head_sha,
            "headRefName": f"factory/issue-{issue_number}-RUN",
            "body": "## Dark Factory PR\n\nCloses #" + str(issue_number),
            "title": "factory: add",
            "closingIssuesReferences": [{"number": issue_number}],
            "labels": [{"name": "factory:needs-review"}],
        }
        gh.pr_comments[pr_number] = []
        gh.pr_checks[pr_number] = (
            checks
            if checks is not None
            else [
                {"name": "ci", "status": "completed", "conclusion": "success"},
            ]
        )
        gh.pr_diffs[pr_number] = diff
        gh.issues[issue_number] = {
            "number": issue_number,
            "title": "add",
            "body": issue_body,
            "labels": [],
            "state": "open",
        }
        return gh

    # gh.* protocol the workflow uses
    def get_pr_view(self, repo: str, pr_number: int) -> dict[str, Any]:
        return dict(self.pr_views[pr_number])

    def get_pr_comments(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        return [dict(c) for c in self.pr_comments.get(pr_number, [])]

    def get_pr_checks(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        return [dict(c) for c in self.pr_checks.get(pr_number, [])]

    def get_pr_diff(self, repo: str, pr_number: int) -> str:
        return self.pr_diffs.get(pr_number, "")

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        if number not in self.issues:
            raise KeyError(number)
        return dict(self.issues[number])

    def add_label(self, repo: str, issue_number: int, label: str) -> None:
        self.label_ops.append(("add", repo, issue_number, label))

    def remove_label(self, repo: str, issue_number: int, label: str) -> None:
        self.label_ops.append(("remove", repo, issue_number, label))

    def comment(self, repo: str, issue_number: int, body: str) -> None:
        self.comments_posted.append((repo, issue_number, body))
        # Also record into pr_comments so subsequent .run() invocations
        # (idempotency test) can see it.
        self.pr_comments.setdefault(issue_number, []).append({"body": body})


_DEFAULT_USAGE: dict[str, int | str] = {
    "input_tokens": 100,
    "output_tokens": 20,
    "cache_read_tokens": 0,
    "source": "claude_json",
}


class FakeRunner:
    """Stub for subprocess_runner; pre-canned RoleResult.

    Pass `clear_token_usage=True` to simulate the runner returning
    `token_usage=None` (cost-ledger-skip test path).
    """

    def __init__(
        self,
        stdout: str = "VERDICT: PASS\nREASON: looks good\n",
        exit_code: int = 0,
        killed: bool = False,
        *,
        clear_token_usage: bool = False,
    ) -> None:
        self.stdout = stdout
        self.exit_code = exit_code
        self.killed = killed
        self._token_usage: dict[str, int | str] | None = (
            None if clear_token_usage else dict(_DEFAULT_USAGE)
        )
        self.calls: list[dict[str, Any]] = []

    def run_role(
        self,
        role: str,
        prompt: str,
        cwd: Path,
        timeout_s: int,
        claude_bin: str = "",
        extra_args: list[str] | None = None,
        claude_args: list[str] | None = None,
        run_dir: Any = None,
    ) -> RoleResult:
        self.calls.append(
            {
                "role": role,
                "prompt": prompt,
                "cwd": cwd,
                "timeout_s": timeout_s,
                "claude_bin": claude_bin,
                "run_dir": run_dir,
            }
        )
        # Deliberately does NOT mirror production subprocess_runner's
        # transcript/exit_code writes -- that wire is covered end-to-end
        # by tests/test_subprocess_runner.py against a real subprocess
        # stub. Mocking it here would let a regression in production
        # run_role slip past these workflow tests.
        return RoleResult(
            stdout=self.stdout,
            stderr="",
            exit_code=self.exit_code,
            duration_s=0.01,
            token_usage=self._token_usage,
            killed=self.killed,
        )


class FakeCostLedger:
    """Records `record(...)` calls for cost-wiring assertions."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def record(
        self,
        role: str,
        run_id: str,
        usage: dict[str, Any],
        iteration_id: int | None = None,
        provider: str | None = None,
        model_id: str | None = None,
    ) -> dict[str, Any]:
        row = {
            "role": role,
            "run_id": run_id,
            "usage": dict(usage),
            "iteration_id": iteration_id,
            "provider": provider,
            "model_id": model_id,
        }
        self.records.append(row)
        return row


@dataclass
class FakeGit:
    """Stub for the `git` module helpers used by validator.

    Phase 1.6 P1: ``tree_files``, ``merge_base``, and ``diff_name_only``
    are provided with safe defaults so tests that don't care about the
    MISSION-artifact pre-flight continue to work unchanged. Tests that
    DO exercise the pre-flight (the dedicated ``test_validator.py`` +
    ``test_mission_artifacts.py`` paths added in this phase) set
    ``tree_files_result`` / ``diff_name_only_result`` explicitly, or
    flip ``tree_files_should_fail`` / ``merge_base_should_fail`` to
    exercise the fail-open branches.
    """

    clone_layout: dict[str, str] = field(default_factory=dict)
    clone_should_fail: bool = False
    calls: list[tuple[str, tuple[Any, ...]]] = field(default_factory=list)
    tree_files_result: list[str] = field(default_factory=list)
    diff_name_only_result: list[str] = field(default_factory=list)
    merge_base_result: str = "fakebase"
    tree_files_should_fail: bool = False
    merge_base_should_fail: bool = False
    diff_name_only_should_fail: bool = False

    GitError = type(
        "GitError",
        (RuntimeError,),
        {
            "__init__": lambda self, args, returncode, stderr: (
                RuntimeError.__init__(self, f"{args} -> {returncode}: {stderr}"),
                setattr(self, "args_list", args),
                setattr(self, "returncode", returncode),
                setattr(self, "stderr", stderr),
            )[0],
        },
    )

    def clone_repo(self, repo: str, dest: Path, *, timeout_s: int = 300) -> None:
        self.calls.append(("clone_repo", (repo, dest)))
        if self.clone_should_fail:
            raise RuntimeError("simulated clone failure")
        dest.mkdir(parents=True, exist_ok=True)
        for rel, content in self.clone_layout.items():
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

    def tree_files(self, clone: Path, *, timeout_s: int = 30) -> list[str]:
        self.calls.append(("tree_files", (clone,)))
        if self.tree_files_should_fail:
            raise self.GitError(["git", "ls-tree"], 1, "simulated tree_files failure")
        return list(self.tree_files_result)

    def merge_base(
        self,
        clone: Path,
        ref_a: str,
        ref_b: str,
        *,
        timeout_s: int = 30,
    ) -> str:
        self.calls.append(("merge_base", (clone, ref_a, ref_b)))
        if self.merge_base_should_fail:
            raise self.GitError(["git", "merge-base"], 1, "simulated merge_base failure")
        return self.merge_base_result

    def diff_name_only(
        self,
        clone: Path,
        base_sha: str,
        *,
        timeout_s: int = 30,
    ) -> list[str]:
        self.calls.append(("diff_name_only", (clone, base_sha)))
        if self.diff_name_only_should_fail:
            raise self.GitError(["git", "diff"], 1, "simulated diff_name_only failure")
        return list(self.diff_name_only_result)


@dataclass
class FakeCompleted:
    returncode: int = 0
    stdout: str = ""
    stderr: str = ""


@dataclass
class FakeSubprocess:
    """Stub for the `subprocess` module used for gate-running + git fetch.

    Programmable per-command-prefix; default returncode=0 for unknown
    commands (so `git fetch ... pull/<N>/head:pr-head` and
    `git checkout pr-head` both succeed unless overridden).
    """

    overrides: dict[str, FakeCompleted] = field(default_factory=dict)
    calls: list[list[str]] = field(default_factory=list)

    def run(
        self,
        args: list[str],
        capture_output: bool = False,
        text: bool = False,
        shell: bool = False,
        cwd: str | None = None,
        timeout: int | None = None,
    ) -> FakeCompleted:
        # KDD-13 self-check: tests assert shell is always False.
        assert shell is False, "validator must call subprocess with shell=False"
        self.calls.append(list(args))
        # Match longest-prefix override.
        joined = " ".join(args)
        best: tuple[str, FakeCompleted] | None = None
        for prefix, completed in self.overrides.items():
            if joined.startswith(prefix):
                if best is None or len(prefix) > len(best[0]):
                    best = (prefix, completed)
        if best is not None:
            return best[1]
        return FakeCompleted(returncode=0, stdout="", stderr="")


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    c = _config(tmp_path)
    c.ensure_dirs()
    return c


def _label_pairs(ops: list[tuple[str, str, int, str]]) -> list[tuple[str, str]]:
    return [(op, label) for (op, _repo, _num, label) in ops]


# ---------------------------------------------------------------------
# parse_verdict
# ---------------------------------------------------------------------


def test_parse_pass() -> None:
    v = validator.parse_verdict("VERDICT: PASS\nREASON: all gates green\n", run_id="R")
    assert v.outcome == "PASS"
    assert v.reason == "all gates green"
    assert v.role == "validator"


def test_parse_needs_fix_lowercase_with_whitespace() -> None:
    v = validator.parse_verdict("   verdict :   needs_fix\n  reason : tests fail\n", run_id="R")
    assert v.outcome == "NEEDS_FIX"
    assert v.reason == "tests fail"


def test_parse_reject() -> None:
    v = validator.parse_verdict("VERDICT: REJECT\nREASON: design flaw\n", run_id="R")
    assert v.outcome == "REJECT"
    assert v.reason == "design flaw"


def test_parse_fallback_on_garbage_returns_needs_fix_not_reject() -> None:
    """Validator's safe default is NEEDS_FIX, not REJECT (REJECT is for
    deliberate rejection only). This is the documented difference from
    triage.parse_verdict's NEEDS_CLARIFICATION fallback."""
    v = validator.parse_verdict("random text with no verdict line", run_id="R")
    assert v.outcome == "NEEDS_FIX"
    assert v.reason == "could not parse validator output"


def test_parse_fallback_on_unknown_token_returns_needs_fix() -> None:
    v = validator.parse_verdict("VERDICT: MAYBE\nREASON: idk", run_id="R")
    assert v.outcome == "NEEDS_FIX"
    assert v.reason == "could not parse validator output"


def test_parse_first_verdict_wins() -> None:
    stdout = "VERDICT: PASS\nREASON: ok\n--later--\nVERDICT: REJECT\nREASON: nope\n"
    v = validator.parse_verdict(stdout, run_id="R")
    assert v.outcome == "PASS"
    assert v.reason == "ok"


def test_parse_missing_reason_uses_placeholder() -> None:
    v = validator.parse_verdict("VERDICT: PASS\n", run_id="R")
    assert v.outcome == "PASS"
    assert v.reason == "(no reason provided)"


# ---------------------------------------------------------------------
# parse_gate_commands
# ---------------------------------------------------------------------


def test_parse_gate_commands_extracts_six_in_order() -> None:
    gates = validator.parse_gate_commands(_GATE_CLAUDE_MD)
    assert gates == [
        "uv sync",
        "uv run pytest -q",
        "uv run ruff check .",
        "uv run ruff format --check .",
        "uv run mypy src",
        "bash scripts/ui-smoke.sh",
    ]


def test_parse_gate_commands_stops_at_next_h2() -> None:
    """The parser must NOT bleed past the next `## ` heading."""
    md = "## Gate commands\n1. `uv sync`\n2. `uv run pytest -q`\n\n## Style\n3. `not-a-gate`\n"
    gates = validator.parse_gate_commands(md)
    assert gates == ["uv sync", "uv run pytest -q"]


def test_parse_gate_commands_missing_section_returns_empty() -> None:
    assert validator.parse_gate_commands("# nothing here") == []


# ---------------------------------------------------------------------
# CI-pending gate
# ---------------------------------------------------------------------


def test_ci_pending_noop_skips_clone_and_critic(cfg: Config) -> None:
    pending_checks = [
        {"name": "ci", "status": "in_progress", "conclusion": None},
    ]
    gh = FakeGh.make(checks=pending_checks)
    runner = FakeRunner()
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()

    result = validator.run(cfg, 50, "RUNCI", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    assert result.outcome == "CI_PENDING_NOOP"
    assert runner.calls == []  # critic NEVER invoked while CI pending
    assert git.calls == []  # no clone
    assert gh.comments_posted == []
    assert gh.label_ops == []


def test_ci_pending_queued_status_also_blocks(cfg: Config) -> None:
    gh = FakeGh.make(checks=[{"name": "ci", "status": "queued", "conclusion": None}])
    runner = FakeRunner()
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()
    result = validator.run(cfg, 50, "RUNQ", gh=gh, runner=runner, git=git, subprocess_mod=sp)
    assert result.outcome == "CI_PENDING_NOOP"


def test_ci_terminal_states_proceed(cfg: Config) -> None:
    """`completed` (with success or any failure) is terminal -> we run."""
    gh = FakeGh.make(checks=[{"name": "ci", "status": "completed", "conclusion": "failure"}])
    runner = FakeRunner(stdout="VERDICT: NEEDS_FIX\nREASON: ci red\n")
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()
    result = validator.run(cfg, 50, "RUNT", gh=gh, runner=runner, git=git, subprocess_mod=sp)
    assert result.outcome == "VERDICT_POSTED"


# ---------------------------------------------------------------------
# Idempotency on head SHA
# ---------------------------------------------------------------------


def test_already_verdict_for_current_head_sha_is_noop(cfg: Config) -> None:
    gh = FakeGh.make()
    head_sha = gh.pr_views[50]["headRefOid"]
    # Pre-seed a comment with the marker for this exact head SHA.
    gh.pr_comments[50] = [
        {
            "body": (
                f"## Dark Factory Validation\n\n**Verdict:** PASS\n\n"
                f"{validator.marker_for(head_sha)}\n"
            ),
        }
    ]
    runner = FakeRunner()
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()

    result = validator.run(cfg, 50, "RUNIDEMP", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    assert result.outcome == "ALREADY_VERDICT_NOOP"
    assert runner.calls == []  # no critic invocation
    assert git.calls == []  # no clone
    # Label-reconcile: the noop path heals labels to match the verdict
    # already on record (PASS -> approved) WITHOUT re-running the critic
    # or re-posting the comment. No new comment is posted.
    pairs = _label_pairs(gh.label_ops)
    assert ("add", labels.APPROVED) in pairs
    assert ("remove", labels.NEEDS_REVIEW) in pairs
    assert gh.comments_posted == []


def test_already_verdict_reconciles_needs_fix_labels(cfg: Config) -> None:
    """The livelock bug: a verdict comment was posted (NEEDS_FIX) but the
    label transition never completed, so the PR is still
    factory:needs-review. Every later tick short-circuits on the
    idempotency guard and never reconciles labels -> infinite livelock.

    After the fix, the noop path must reconcile labels to the verdict
    already on record (NEEDS_FIX -> needs-fix, remove needs-review)
    WITHOUT re-running the critic or re-posting the comment.
    """
    gh = FakeGh.make()
    head_sha = gh.pr_views[50]["headRefOid"]
    # PR still carries factory:needs-review (interrupted between
    # comment-post and label-apply).
    assert gh.pr_views[50]["labels"] == [{"name": labels.NEEDS_REVIEW}]
    gh.pr_comments[50] = [
        {
            "body": (
                f"## Dark Factory Validation\n\n**Verdict:** NEEDS_FIX\n\n"
                f"**Reason:** something to fix\n\n"
                f"{validator.marker_for(head_sha)}\n"
            ),
        }
    ]
    runner = FakeRunner()
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()

    result = validator.run(cfg, 50, "RUNRECON", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    # Result shape unchanged: still the idempotency noop.
    assert result.outcome == "ALREADY_VERDICT_NOOP"
    assert runner.calls == []  # critic NEVER re-invoked
    assert git.calls == []  # no clone
    # Labels reconciled to the verdict on record -- the fix for the livelock.
    pairs = _label_pairs(gh.label_ops)
    assert ("add", labels.NEEDS_FIX) in pairs
    assert ("remove", labels.NEEDS_REVIEW) in pairs
    # No new comment posted -- reconcile is labels-only.
    assert gh.comments_posted == []


def test_already_verdict_reconciles_reject_to_needs_fix(cfg: Config) -> None:
    """A legacy/literal REJECT verdict comment reconciles to needs-fix, NOT
    factory:rejected -- _apply_labels' label_map maps REJECT -> NEEDS_FIX, so
    the reconcile path preserves the reject-invariant (a built PR is never
    terminally rejected) exactly like the live validate path. Also pins the
    literal "REJECT" token in the accepted-outcome tuple.
    """
    gh = FakeGh.make()
    head_sha = gh.pr_views[50]["headRefOid"]
    assert gh.pr_views[50]["labels"] == [{"name": labels.NEEDS_REVIEW}]
    gh.pr_comments[50] = [
        {
            "body": (
                f"## Dark Factory Validation\n\n**Verdict:** REJECT\n\n"
                f"**Reason:** legacy reject comment\n\n"
                f"{validator.marker_for(head_sha)}\n"
            ),
        }
    ]
    runner = FakeRunner()
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()

    result = validator.run(cfg, 50, "RUNRECREJ", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    assert result.outcome == "ALREADY_VERDICT_NOOP"
    assert runner.calls == []
    pairs = _label_pairs(gh.label_ops)
    assert ("add", labels.NEEDS_FIX) in pairs
    assert ("remove", labels.NEEDS_REVIEW) in pairs
    # Reject-invariant: reconcile never routes a built PR to factory:rejected.
    assert ("add", "factory:rejected") not in pairs


def test_already_verdict_reconcile_is_safe_noop_when_labels_correct(cfg: Config) -> None:
    """Reconcile is idempotent: a PR whose comment says NEEDS_FIX and
    which is ALREADY correctly labeled needs-fix must not raise.

    (`_apply_labels`'s gh ops are idempotent add/remove; re-applying
    the same destination is harmless.)
    """
    gh = FakeGh.make()
    head_sha = gh.pr_views[50]["headRefOid"]
    # Already correctly labeled (needs-fix, no needs-review).
    gh.pr_views[50]["labels"] = [{"name": labels.NEEDS_FIX}]
    gh.pr_comments[50] = [
        {
            "body": (
                f"## Dark Factory Validation\n\n**Verdict:** NEEDS_FIX\n\n"
                f"{validator.marker_for(head_sha)}\n"
            ),
        }
    ]
    runner = FakeRunner()
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()

    result = validator.run(cfg, 50, "RUNRECOK", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    assert result.outcome == "ALREADY_VERDICT_NOOP"
    assert runner.calls == []
    # Reconcile re-applies (idempotent) needs-fix / removes needs-review;
    # the key assertion is that it does NOT raise.
    pairs = _label_pairs(gh.label_ops)
    assert ("add", labels.NEEDS_FIX) in pairs


def test_already_verdict_reconciles_needs_human_via_dedicated_helper(cfg: Config) -> None:
    """A NEEDS_HUMAN verdict comment must reconcile through
    `_apply_needs_human_label` (add needs-human, remove needs-review),
    NOT through `_apply_labels` (whose label_map has no NEEDS_HUMAN key
    and would KeyError).
    """
    gh = FakeGh.make()
    head_sha = gh.pr_views[50]["headRefOid"]
    gh.pr_comments[50] = [
        {
            "body": (
                f"## Dark Factory Validation\n\n**Verdict:** NEEDS_HUMAN\n\n"
                f"**Reason:** no linked issue found -- manual triage required.\n\n"
                f"{validator.marker_for(head_sha)}\n"
            ),
        }
    ]
    runner = FakeRunner()
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()

    result = validator.run(cfg, 50, "RUNRECHUM", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    assert result.outcome == "ALREADY_VERDICT_NOOP"
    assert runner.calls == []
    pairs = _label_pairs(gh.label_ops)
    assert ("add", labels.NEEDS_HUMAN) in pairs
    assert ("remove", labels.NEEDS_REVIEW) in pairs
    # NEEDS_HUMAN must NOT be routed as a verdict destination label.
    assert ("add", labels.NEEDS_FIX) not in pairs
    assert ("add", labels.APPROVED) not in pairs


def test_already_verdict_unreconciled_bumps_role_attempts(cfg: Config) -> None:
    """A marked comment whose Verdict line is unparseable (or absent)
    can't be reconciled to a known label. As a DLQ safety net (so
    recovery case5's per-role cap can eventually fire and break the
    livelock), the noop path bumps the validator role_attempts counter
    keyed by the linked issue.
    """
    s = State(cfg.state_dir / "state.db")
    gh = FakeGh.make()
    head_sha = gh.pr_views[50]["headRefOid"]
    linked_issue = gh.pr_views[50]["closingIssuesReferences"][0]["number"]
    # Marked comment, but no parseable **Verdict:** line.
    gh.pr_comments[50] = [
        {
            "body": (
                f"## Dark Factory Validation\n\n(marker only, no verdict line)\n\n"
                f"{validator.marker_for(head_sha)}\n"
            ),
        }
    ]
    runner = FakeRunner()
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()

    result = validator.run(
        cfg, 50, "RUNRECDLQ", gh=gh, runner=runner, git=git, subprocess_mod=sp, state=s
    )

    assert result.outcome == "ALREADY_VERDICT_NOOP"
    assert runner.calls == []
    # No verdict-label reconcile happened (nothing to reconcile to).
    pairs = _label_pairs(gh.label_ops)
    assert ("add", labels.NEEDS_FIX) not in pairs
    assert ("add", labels.APPROVED) not in pairs
    # DLQ safety net: role_attempts bumped for the linked issue.
    count, _last = s.role_attempts(linked_issue, "validator")
    assert count == 1


def test_marker_for_uses_short_sha() -> None:
    long_sha = "deadbeefcafebabe1234567890abcdef12345678"
    marker = validator.marker_for(long_sha)
    assert "head=deadbee" in marker
    assert "factory:validator" in marker


def test_marker_for_short_sha_passes_through() -> None:
    """Already-short SHAs (rare) shouldn't crash the slicer."""
    assert "head=abc" in validator.marker_for("abc")


def test_idempotency_re_run_after_post_pr_update_picks_new_sha(cfg: Config) -> None:
    """When post-pr-update advances head SHA, a stale marker doesn't block the re-run."""
    gh = FakeGh.make()
    # Old marker for a DIFFERENT SHA -- must NOT block.
    gh.pr_comments[50] = [
        {"body": f"## Dark Factory Validation\n{validator.marker_for('0000000aaaaaaaa')}\n"}
    ]
    runner = FakeRunner(stdout="VERDICT: PASS\nREASON: ok\n")
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()

    result = validator.run(cfg, 50, "RUNNEW", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    assert result.outcome == "VERDICT_POSTED"
    assert runner.calls != []


# ---------------------------------------------------------------------
# End-to-end verdict paths
# ---------------------------------------------------------------------


def test_run_pass_path_posts_comment_and_labels(cfg: Config) -> None:
    gh = FakeGh.make()
    runner = FakeRunner(stdout="VERDICT: PASS\nREASON: gates green and diff implements spec\n")
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()

    result = validator.run(cfg, 50, "RUNPASS", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    assert result.outcome == "VERDICT_POSTED"
    assert result.verdict is not None
    assert result.verdict.outcome == "PASS"
    # Comment posted with marker.
    assert len(gh.comments_posted) == 1
    repo, target_pr, body = gh.comments_posted[0]
    assert repo == "target/repo"
    assert target_pr == 50
    assert "## Dark Factory Validation" in body
    assert "PASS" in body
    assert validator.marker_for(gh.pr_views[50]["headRefOid"]) in body
    # Labels: add factory:approved, remove factory:needs-review.
    pairs = _label_pairs(gh.label_ops)
    assert ("add", "factory:approved") in pairs
    assert ("remove", "factory:needs-review") in pairs
    # Add destination FIRST.
    assert pairs.index(("add", "factory:approved")) < pairs.index(
        ("remove", "factory:needs-review")
    )


def test_run_needs_fix_path_labels(cfg: Config) -> None:
    gh = FakeGh.make()
    runner = FakeRunner(stdout="VERDICT: NEEDS_FIX\nREASON: pytest red on add(0,0)\n")
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()

    result = validator.run(cfg, 50, "RUNFIX", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    assert result.outcome == "VERDICT_POSTED"
    assert result.verdict is not None
    assert result.verdict.outcome == "NEEDS_FIX"
    pairs = _label_pairs(gh.label_ops)
    assert ("add", "factory:needs-fix") in pairs
    assert ("remove", "factory:needs-review") in pairs


def test_run_reject_downgraded_to_needs_fix_never_rejected(cfg: Config) -> None:
    """Reject-invariant (settled 2026-07-02): a model REJECT on a BUILT PR is
    downgraded to NEEDS_FIX before labels are applied, so the PR gets
    `factory:needs-fix` (a fix-pr retry) and NEVER terminal `factory:rejected`.
    `rejected` is triage-only; the validator can't kill a fixable PR.

    Regression for the live v5 soak `void_furnace_calc` PR #181, where the
    lone open critic REJECTed over a fixable `ModuleNotFoundError: No module
    named 'src'` (a src-layout issue a fix-pr attempt clears).
    """
    gh = FakeGh.make()
    runner = FakeRunner(stdout="VERDICT: REJECT\nREASON: design contradicts HI-1\n")
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()

    result = validator.run(cfg, 50, "RUNREJ", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    assert result.outcome == "VERDICT_POSTED"
    assert result.verdict is not None
    assert result.verdict.outcome == "NEEDS_FIX"
    # The model's rejection rationale is preserved for the coder's fix-pr attempt.
    assert "design contradicts HI-1" in result.verdict.reason
    pairs = _label_pairs(gh.label_ops)
    assert ("add", "factory:needs-fix") in pairs
    assert ("add", "factory:rejected") not in pairs
    assert ("remove", "factory:needs-review") in pairs


def test_reject_to_needs_fix_pure_function() -> None:
    """Unit: `_reject_to_needs_fix` downgrades REJECT -> NEEDS_FIX (reason +
    raw_output preserved) and is a pass-through for PASS / NEEDS_FIX.
    """
    rej = Verdict(
        outcome="REJECT",
        reason="design is unsound",
        raw_output="raw",
        role="validator",
        run_id="R",
    )
    out = validator._reject_to_needs_fix(rej, run_id="R")
    assert out.outcome == "NEEDS_FIX"
    assert "design is unsound" in out.reason  # model rationale preserved
    assert out.raw_output == "raw"
    assert out.role == "validator"

    # Pass-through: non-REJECT verdicts are returned unchanged (same object).
    for keep in ("PASS", "NEEDS_FIX"):
        same = Verdict(
            outcome=keep,  # type: ignore[arg-type]
            reason="r",
            raw_output="x",
            role="validator",
            run_id="R",
        )
        assert validator._reject_to_needs_fix(same, run_id="R") is same


def test_run_invokes_runner_with_10min_cap_and_validator_role(cfg: Config) -> None:
    gh = FakeGh.make()
    runner = FakeRunner()
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()

    validator.run(cfg, 50, "RUNTC", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    # Phase M Step M4: primary role tag is now ``validator_primary``;
    # the adversarial slot is gated behind DEEPSEEK_API_KEY (absent
    # in this test) so only one call lands here.
    assert len(runner.calls) == 1
    call = runner.calls[0]
    assert call["role"] == "validator_primary"
    assert call["timeout_s"] == 600
    # cwd is the cloned PR head dir.
    assert call["cwd"] == cfg.runs_dir / "RUNTC" / "clone"


# ---------------------------------------------------------------------
# UI-smoke-fail path
# ---------------------------------------------------------------------


def test_ui_smoke_fail_still_invokes_critic_with_failure_output(cfg: Config) -> None:
    """Gates run even on failure -- critic gets the full picture and decides."""
    gh = FakeGh.make()
    sp = FakeSubprocess(
        overrides={
            "bash scripts/ui-smoke.sh": FakeCompleted(
                returncode=1, stdout="UI smoke broke\n", stderr="exit 1"
            )
        }
    )
    runner = FakeRunner(stdout="VERDICT: NEEDS_FIX\nREASON: ui smoke red\n")
    git = FakeGit(clone_layout=_governance_layout())

    result = validator.run(cfg, 50, "RUNUI", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    assert result.outcome == "VERDICT_POSTED"
    assert result.verdict is not None
    assert result.verdict.outcome == "NEEDS_FIX"
    # The critic prompt should contain the UI smoke failure output AND
    # the captured exit code.
    assert len(runner.calls) == 1
    prompt = runner.calls[0]["prompt"]
    assert "UI smoke broke" in prompt
    assert "exit_code=1" in prompt
    # All 6 gates were attempted (continue-on-failure).
    gate_runs = [c for c in sp.calls if c[0] != "git"]
    # uv sync, uv run pytest, uv run ruff check, uv run ruff format,
    # uv run mypy, bash scripts/ui-smoke.sh = 6.
    assert len(gate_runs) == 6


def test_pytest_fail_recorded_in_prompt(cfg: Config) -> None:
    gh = FakeGh.make()
    sp = FakeSubprocess(
        overrides={
            "uv run pytest": FakeCompleted(
                returncode=1, stdout="FAILED tests/test_add.py::test_add_zero", stderr=""
            )
        }
    )
    runner = FakeRunner(stdout="VERDICT: NEEDS_FIX\nREASON: pytest red\n")
    git = FakeGit(clone_layout=_governance_layout())

    validator.run(cfg, 50, "RUNPYTF", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    prompt = runner.calls[0]["prompt"]
    assert "FAILED tests/test_add.py" in prompt


# ---------------------------------------------------------------------
# CI-flake retry path (concept: noop tick N, post tick N+1)
# ---------------------------------------------------------------------


def test_ci_flake_then_terminal_two_ticks(cfg: Config) -> None:
    """Tick 1: CI in_progress -> noop. Tick 2: CI completed -> verdict posts.

    This proves both legs of the conceptual retry: the workflow is
    naturally resilient to flapping CI without a global retry budget.
    """
    gh = FakeGh.make(checks=[{"name": "ci", "status": "in_progress", "conclusion": None}])
    runner = FakeRunner(stdout="VERDICT: PASS\nREASON: ok\n")
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()

    r1 = validator.run(cfg, 50, "RUN1", gh=gh, runner=runner, git=git, subprocess_mod=sp)
    assert r1.outcome == "CI_PENDING_NOOP"

    # Now CI flips to terminal. Must use a NEW run_id -- runs/<run_id>
    # is per-tick (KDD-7).
    gh.pr_checks[50] = [{"name": "ci", "status": "completed", "conclusion": "success"}]
    r2 = validator.run(cfg, 50, "RUN2", gh=gh, runner=runner, git=git, subprocess_mod=sp)
    assert r2.outcome == "VERDICT_POSTED"
    assert r2.verdict is not None
    assert r2.verdict.outcome == "PASS"


# ---------------------------------------------------------------------
# Subprocess-fail path
# ---------------------------------------------------------------------


def test_subprocess_fail_posts_needs_fix_comment(cfg: Config) -> None:
    gh = FakeGh.make()
    runner = FakeRunner(stdout="", exit_code=1, killed=False)
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()

    result = validator.run(cfg, 50, "RUNSF", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    assert result.outcome == "SUBPROCESS_FAIL"
    assert result.verdict is not None
    assert result.verdict.outcome == "NEEDS_FIX"
    # Comment + label were applied even on subprocess failure.
    assert len(gh.comments_posted) == 1
    pairs = _label_pairs(gh.label_ops)
    assert ("add", "factory:needs-fix") in pairs
    assert ("remove", "factory:needs-review") in pairs


def test_subprocess_killed_posts_needs_fix_comment(cfg: Config) -> None:
    gh = FakeGh.make()
    runner = FakeRunner(stdout="", exit_code=0, killed=True)
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()

    result = validator.run(cfg, 50, "RUNSK", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    assert result.outcome == "SUBPROCESS_FAIL"
    assert result.verdict is not None
    assert "killed" in result.verdict.reason


# ---------------------------------------------------------------------
# GATE_RUN_FAIL paths (clone fail / CLAUDE.md missing / no gates)
# ---------------------------------------------------------------------


def test_clone_failure_returns_gate_run_fail(cfg: Config) -> None:
    gh = FakeGh.make()
    runner = FakeRunner()
    git = FakeGit(clone_should_fail=True)
    sp = FakeSubprocess()

    result = validator.run(cfg, 50, "RUNCF", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    assert result.outcome == "GATE_RUN_FAIL"
    assert "clone failed" in result.reason
    assert runner.calls == []


def test_missing_claude_md_returns_gate_run_fail(cfg: Config) -> None:
    layout = _governance_layout()
    layout.pop("CLAUDE.md")
    gh = FakeGh.make()
    runner = FakeRunner()
    git = FakeGit(clone_layout=layout)
    sp = FakeSubprocess()

    result = validator.run(cfg, 50, "RUNCM", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    assert result.outcome == "GATE_RUN_FAIL"
    assert "CLAUDE.md" in result.reason


def test_empty_gate_section_returns_gate_run_fail(cfg: Config) -> None:
    layout = _governance_layout()
    layout["CLAUDE.md"] = "# CLAUDE.md\n\nNo gate section here.\n"
    gh = FakeGh.make()
    runner = FakeRunner()
    git = FakeGit(clone_layout=layout)
    sp = FakeSubprocess()

    result = validator.run(cfg, 50, "RUNEG", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    assert result.outcome == "GATE_RUN_FAIL"
    assert "no gate commands" in result.reason


# ---------------------------------------------------------------------
# Holdout invariant: validator only passes the 6 strict inputs
# ---------------------------------------------------------------------


def test_holdout_signature_is_kwarg_only_six_inputs() -> None:
    """Structural guarantee that the validator can ONLY pass the six holdout
    inputs to the critic prompt builder."""
    sig = inspect.signature(holdout.build_critic_prompt)
    params = sig.parameters
    # All six are keyword-only (the `*` separator in build_critic_prompt).
    expected = {"issue_body", "diff", "pytest_output", "ui_smoke_output", "ci_status", "gates"}
    assert set(params.keys()) == expected
    for name in expected:
        assert params[name].kind == inspect.Parameter.KEYWORD_ONLY


def test_validator_prompt_does_not_leak_coder_artifacts(cfg: Config) -> None:
    """Smoke check that the rendered prompt sent to the critic does NOT
    contain any of the canonical coder-artifact strings outside the
    `<issue_body>` block.

    This is a runtime echo of the structural test in test_holdout.py:
    even if the validator workflow passed extra context, the prompt
    builder's signature would reject it -- but we also verify here that
    the workflow doesn't sneak coder artifacts into one of the six
    allowed slots (e.g. by stuffing the PR description into issue_body).
    """
    coder_artifacts = [
        "## Plan",
        "rationale:",
        "My approach",
        "PR description",
        "Co-Authored-By",
    ]
    issue_body = "Implement add(a, b) that returns a + b. Acceptance: pytest green."
    gh = FakeGh.make(issue_body=issue_body)
    runner = FakeRunner()
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()

    validator.run(cfg, 50, "RUNHO", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    prompt = runner.calls[0]["prompt"]
    # Issue body itself appears (linked-issue resolution worked).
    assert issue_body in prompt
    # PR body (which contains "## Dark Factory PR" + Closes #) should
    # NOT have been substituted in -- linked-issue body wins.
    assert "## Dark Factory PR" not in prompt
    # And no coder-artifact phrases bleed in.
    for art in coder_artifacts:
        assert art not in prompt, f"coder artifact {art!r} leaked into validator prompt"


def test_validator_resolves_linked_issue_body_not_pr_description(cfg: Config) -> None:
    """When the PR has `closingIssuesReferences`, the validator must use
    the linked issue body (the SPEC), NOT the PR body (which is the
    coder's narrative -- forbidden by the holdout invariant)."""
    gh = FakeGh.make(issue_body="THE-REAL-SPEC-BODY")
    # Set the PR body to something that should NEVER reach the critic.
    gh.pr_views[50]["body"] = "## Dark Factory PR\n\nMY APPROACH: redacted\n"
    runner = FakeRunner()
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()

    validator.run(cfg, 50, "RUNRES", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    prompt = runner.calls[0]["prompt"]
    assert "THE-REAL-SPEC-BODY" in prompt
    assert "MY APPROACH" not in prompt


def test_validator_prompt_includes_all_six_inputs(cfg: Config) -> None:
    gh = FakeGh.make(
        issue_body="SPEC-MARKER",
        diff="DIFF-MARKER",
    )
    sp = FakeSubprocess(
        overrides={
            "uv run pytest": FakeCompleted(returncode=0, stdout="PYTEST-MARKER", stderr=""),
            "bash scripts/ui-smoke.sh": FakeCompleted(
                returncode=0, stdout="UISMOKE-MARKER", stderr=""
            ),
        }
    )
    runner = FakeRunner()
    git = FakeGit(clone_layout=_governance_layout())

    validator.run(cfg, 50, "RUNALL", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    prompt = runner.calls[0]["prompt"]
    assert "SPEC-MARKER" in prompt
    assert "DIFF-MARKER" in prompt
    assert "PYTEST-MARKER" in prompt
    assert "UISMOKE-MARKER" in prompt
    # CI status text + gate commands (rendered into the prompt).
    assert "uv run pytest -q" in prompt  # gate text appears in template
    assert "bash scripts/ui-smoke.sh" in prompt
    assert "ci" in prompt  # status line includes the check name


# ---------------------------------------------------------------------
# KDD-13 + run-id safety
# ---------------------------------------------------------------------


def test_run_rejects_unsafe_run_id(cfg: Config) -> None:
    gh = FakeGh.make()
    runner = FakeRunner()
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()
    with pytest.raises(ValueError, match="path traversal"):
        validator.run(
            cfg,
            50,
            "../etc/passwd",
            gh=gh,
            runner=runner,
            git=git,
            subprocess_mod=sp,
        )


def test_subprocess_calls_use_args_list_and_shell_false(cfg: Config) -> None:
    """KDD-13 self-check: every subprocess call by validator must use
    args=[...] and shell=False. The FakeSubprocess.run asserts shell=False
    on every invocation; this test additionally verifies that args is
    always a list (never a string)."""
    gh = FakeGh.make()
    runner = FakeRunner()
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()
    validator.run(cfg, 50, "RUNKDD", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    assert sp.calls != []
    for call_args in sp.calls:
        assert isinstance(call_args, list)
        # Every element must be a string -- no `&&`, no shell metacharacters.
        for token in call_args:
            assert isinstance(token, str)


# ---------------------------------------------------------------------
# Run-dir artifact persistence
# ---------------------------------------------------------------------


def test_run_persists_artifacts(cfg: Config) -> None:
    """``validator_prompt.txt`` + ``validator_gates.txt`` are the
    convenience artifacts the validator workflow writes at the top
    level. Raw stdout/stderr land in ``transcripts/validator.log`` via
    the RunDir handle (single source of truth per H1) -- they are NOT
    mirrored at the top level.
    """
    gh = FakeGh.make()
    runner = FakeRunner(stdout="VERDICT: PASS\nREASON: ok\n")
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess(
        overrides={"uv run pytest": FakeCompleted(returncode=0, stdout="ok", stderr="")}
    )

    validator.run(cfg, 50, "RUNAR", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    run_dir = cfg.runs_dir / "RUNAR"
    assert (run_dir / "validator_prompt.txt").read_text(encoding="utf-8")
    gates_log = (run_dir / "validator_gates.txt").read_text(encoding="utf-8")
    assert "uv sync" in gates_log
    assert "bash scripts/ui-smoke.sh" in gates_log
    # Single-source-of-truth check: no flat stdout/stderr mirror.
    assert not (run_dir / "validator_stdout.txt").exists()
    assert not (run_dir / "validator_stderr.txt").exists()


# ---------------------------------------------------------------------
# Comment formatting -- marker presence
# ---------------------------------------------------------------------


def test_comment_includes_marker_on_every_path(cfg: Config) -> None:
    """Every comment posted must include the head-SHA marker for
    idempotency to work on the next tick."""
    for stdout, _expected in [
        ("VERDICT: PASS\nREASON: ok\n", "PASS"),
        ("VERDICT: NEEDS_FIX\nREASON: try again\n", "NEEDS_FIX"),
        ("VERDICT: REJECT\nREASON: stop\n", "REJECT"),
    ]:
        gh = FakeGh.make()
        head_sha = gh.pr_views[50]["headRefOid"]
        runner = FakeRunner(stdout=stdout)
        git = FakeGit(clone_layout=_governance_layout())
        sp = FakeSubprocess()
        validator.run(cfg, 50, f"RUN_{_expected}", gh=gh, runner=runner, git=git, subprocess_mod=sp)
        assert len(gh.comments_posted) == 1
        body = gh.comments_posted[0][2]
        assert validator.marker_for(head_sha) in body
        # Marker uses short-SHA prefix.
        short = head_sha[:7]
        assert short in body


# ---------------------------------------------------------------------
# Result type wiring
# ---------------------------------------------------------------------


def test_validator_result_is_frozen_dataclass() -> None:
    r = ValidatorResult(
        outcome="VERDICT_POSTED",
        verdict=None,
        pr_number=1,
        run_id="X",
        head_sha="abc",
        reason="r",
    )
    with pytest.raises(Exception):  # noqa: B017 -- frozen dataclass raises FrozenInstanceError
        r.outcome = "GATE_RUN_FAIL"  # type: ignore[misc]


def test_orchestrator_dispatches_validate(cfg: Config) -> None:
    """Wire-up smoke test: the orchestrator's _dispatch_workflow imports
    and invokes validator.run for the 'validate' action kind."""
    from void_furnace import orchestrator
    from void_furnace.cost import CostLedger
    from void_furnace.state import State

    gh = FakeGh.make()
    git_stub = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()

    # Monkeypatch validator.run to capture the call -- we don't want to
    # exercise the full clone path through the orchestrator path; the
    # other tests already cover validator.run end-to-end.
    captured: dict[str, Any] = {}
    real_run = validator.run

    def spy_run(
        config: Config,
        pr_number: int,
        run_id: str,
        *,
        gh: Any = None,
        runner: Any = None,
        git: Any = None,
        subprocess_mod: Any = None,
        cost_ledger: Any = None,
        state: Any = None,
        iteration_id: int | None = None,
    ) -> ValidatorResult:
        captured["pr_number"] = pr_number
        captured["run_id"] = run_id
        captured["cost_ledger"] = cost_ledger
        captured["state"] = state
        captured["iteration_id"] = iteration_id
        return real_run(
            config,
            pr_number,
            run_id,
            gh=gh or FakeGh.make(),
            runner=runner or FakeRunner(),
            git=git or git_stub,
            subprocess_mod=sp,
            cost_ledger=cost_ledger,
            state=state,
            iteration_id=iteration_id,
        )

    validator.run = spy_run  # type: ignore[assignment]
    try:
        action = orchestrator.Action(kind="validate", issue_number=42, pr_number=50)
        state = State(cfg.db_path)
        cost = CostLedger(cfg.cost_ledger_path, cfg.runs_dir, cfg.daily_budget_usd)
        try:
            orchestrator._dispatch_workflow(action, cfg, state, gh, cost, "RID")
        finally:
            state.close()
        assert captured.get("pr_number") == 50
        assert captured.get("run_id") == "RID"
        # H2 silent-wiring guard: the orchestrator MUST pass the live
        # State handle through to the workflow. If a future refactor
        # drops state= from the call site, role_attempts never bumps,
        # recovery case 5 never fires, and the factory silent-loops on
        # poison PRs. Producer-consumer integration test per
        # code-quality.md.
        assert captured["state"] is not None
        assert isinstance(captured["state"], State)
        # iteration_id was not supplied at the dispatch call site here, so
        # it must default to None when threaded through (Phase A seam:
        # tests/test_iteration_propagation.py covers the non-None path
        # through tick()).
        assert captured["iteration_id"] is None
    finally:
        validator.run = real_run  # type: ignore[assignment]


# ---------------------------------------------------------------------
# Misc parser sanity (defensive against drift)
# ---------------------------------------------------------------------


def test_parse_gate_commands_with_indented_numbered_lines() -> None:
    """Tolerate leading whitespace on the numbered lines."""
    md = "## Gate commands\n   1. `uv sync`\n   2. `uv run pytest -q`\n"
    gates = validator.parse_gate_commands(md)
    assert gates == ["uv sync", "uv run pytest -q"]


def test_gate_line_regex_skips_unrelated_lines() -> None:
    r"""Lines that aren't `N. \`<cmd>\`` shape must not be picked up."""
    md = (
        "## Gate commands\n"
        "Some prose between header and list.\n"
        "1. `uv sync`\n"
        "Not a gate line.\n"
        "2. `uv run pytest -q`\n"
    )
    gates = validator.parse_gate_commands(md)
    assert gates == ["uv sync", "uv run pytest -q"]


def test_marker_regex_round_trip() -> None:
    """marker_for output must match the documented `<!-- factory:validator
    head=<short> -->` shape exactly.

    H2 widened the embedded SHA from 7 chars to 12 chars to close the
    theoretical collision surface Inv 04 flagged; this asserts the new
    width is what marker_for emits.
    """
    sha = "deadbeefcafebabe1234567890abcdef12345678"
    marker = validator.marker_for(sha)
    pat = re.compile(r"<!-- factory:validator head=[0-9a-f]{12} -->")
    assert pat.fullmatch(marker.strip()) is not None
    # Concrete check: H2 widening means the FIRST 12 chars are embedded,
    # not just 7.
    assert "head=deadbeefcafe" in marker


def test_already_has_verdict_matches_new_12char_marker(cfg: Config) -> None:
    """Forward path: a comment posted at H2 (12-char marker) MUST be
    detected on subsequent ticks."""
    sha = "deadbeefcafebabe1234567890abcdef12345678"
    new_marker = validator.marker_for(sha)
    comments = [{"body": f"## Dark Factory Validation\n...\n{new_marker}\n"}]
    assert validator._already_has_verdict(comments, sha) is True


def test_already_has_verdict_rejects_unrelated_sha(cfg: Config) -> None:
    """A marker for a DIFFERENT head SHA must not block the re-run --
    that's the post-pr-update advance case."""
    sha = "deadbeefcafebabe1234567890abcdef12345678"
    other_marker = "<!-- factory:validator head=00000000 -->"
    comments = [{"body": f"Old verdict for old head:\n{other_marker}\n"}]
    assert validator._already_has_verdict(comments, sha) is False


# ---------------------------------------------------------------------
# NO_LINKED_ISSUE: holdout invariant -- never substitute PR body for spec
# ---------------------------------------------------------------------


def test_no_linked_issue_routes_to_needs_human(cfg: Config) -> None:
    """PR with empty `closingIssuesReferences` must NOT invoke the critic.

    The PR body is a coder artifact; substituting it would silently
    violate the holdout invariant (KDD-2). Instead: label
    `factory:needs-human`, post a Dark Factory marker comment for
    idempotency, and return NO_LINKED_ISSUE.
    """
    gh = FakeGh.make()
    # Strip the linked-issue reference -- this is the failure case.
    gh.pr_views[50]["closingIssuesReferences"] = []
    runner = FakeRunner()
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()

    result = validator.run(cfg, 50, "RUNNLI", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    assert result.outcome == "NO_LINKED_ISSUE"
    assert result.verdict is None
    # Critic was NEVER invoked -- structural holdout guarantee.
    assert runner.calls == []
    # Clone never happens either (we abort before clone).
    assert git.calls == []
    # factory:needs-human applied; factory:needs-review removed.
    pairs = _label_pairs(gh.label_ops)
    assert ("add", "factory:needs-human") in pairs
    assert ("remove", "factory:needs-review") in pairs
    # Marker comment was posted (idempotency on same head SHA).
    assert len(gh.comments_posted) == 1
    body = gh.comments_posted[0][2]
    assert "no linked issue" in body.lower()
    assert "manual triage" in body.lower()
    head_sha = gh.pr_views[50]["headRefOid"]
    assert validator.marker_for(head_sha) in body

    # Idempotency: re-run on the same head SHA noops.
    result2 = validator.run(cfg, 50, "RUNNLI2", gh=gh, runner=runner, git=git, subprocess_mod=sp)
    assert result2.outcome == "ALREADY_VERDICT_NOOP"


def test_get_issue_failure_routes_to_needs_human(cfg: Config) -> None:
    """If `gh.get_issue` raises, treat it as if the issue couldn't be
    resolved -- route to NO_LINKED_ISSUE, NOT silent PR-body fallback.
    """
    gh = FakeGh.make()
    # Reference an issue number that isn't in gh.issues -- get_issue raises KeyError.
    gh.pr_views[50]["closingIssuesReferences"] = [{"number": 9999}]
    runner = FakeRunner()
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()

    result = validator.run(cfg, 50, "RUNNLI3", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    assert result.outcome == "NO_LINKED_ISSUE"
    assert runner.calls == []
    pairs = _label_pairs(gh.label_ops)
    assert ("add", "factory:needs-human") in pairs
    assert ("remove", "factory:needs-review") in pairs


def test_pr_body_never_substitutes_for_issue_body_on_failure(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The holdout-prompt builder must NEVER be called on the failure path.

    We replace `holdout.build_critic_prompt` with a bomb -- if anything
    on the NO_LINKED_ISSUE path tried to construct a prompt, this test
    fails loudly. This is the structural guarantee.
    """

    def _bomb(**_kwargs: Any) -> str:
        raise AssertionError(
            "holdout.build_critic_prompt was called on NO_LINKED_ISSUE path -- "
            "this is the holdout-invariant violation we are forbidding"
        )

    monkeypatch.setattr(validator.holdout, "build_critic_prompt", _bomb)

    gh = FakeGh.make()
    # No linked issue.
    gh.pr_views[50]["closingIssuesReferences"] = []
    # Plant a tempting PR body that the OLD code would have used as fallback.
    gh.pr_views[50]["body"] = "FORBIDDEN-PR-BODY-FALLBACK"
    runner = FakeRunner()
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()

    result = validator.run(cfg, 50, "RUNBOMB", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    assert result.outcome == "NO_LINKED_ISSUE"
    # And just to be paranoid: the PR body string never appeared anywhere
    # the runner could have seen.
    assert runner.calls == []


# ---------------------------------------------------------------------
# Label-update partial-failure visibility (MEDIUM)
# ---------------------------------------------------------------------


def test_label_update_partial_failure_sets_inconsistent_flag(
    cfg: Config, caplog: pytest.LogCaptureFixture
) -> None:
    """If `gh.remove_label` raises after a successful `add_label`, the
    PR is left in a label-inconsistent state. The validator's outcome
    stays VERDICT_POSTED (the verdict comment was posted), but
    `label_inconsistent=True` surfaces the inconsistency to the
    orchestrator/operator. Recovery is a future-step concern.
    """
    import logging as _logging

    gh = FakeGh.make()

    def _fail_remove(repo: str, issue_number: int, label: str) -> None:
        raise RuntimeError("simulated GitHub 5xx on remove_label")

    gh.remove_label = _fail_remove  # type: ignore[method-assign]

    runner = FakeRunner(stdout="VERDICT: PASS\nREASON: ok\n")
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()

    with caplog.at_level(_logging.WARNING, logger="void_furnace.workflows.validator"):
        result = validator.run(cfg, 50, "RUNLI", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    assert result.outcome == "VERDICT_POSTED"
    assert result.verdict is not None
    assert result.verdict.outcome == "PASS"
    # The flag is the visibility signal.
    assert result.label_inconsistent is True
    # add_label succeeded; remove_label was attempted.
    pairs = _label_pairs(gh.label_ops)
    assert ("add", "factory:approved") in pairs
    # remove was attempted but raised -- it doesn't appear in label_ops.
    # WARNING-level log emitted with structured fields.
    warn_records = [
        r
        for r in caplog.records
        if r.levelno == _logging.WARNING and "remove_needs_review_failed" in r.message
    ]
    assert warn_records, "expected WARNING log on remove_label failure"
    rec = warn_records[0]
    assert getattr(rec, "operation", None) == "remove"
    assert getattr(rec, "label", None) == "factory:needs-review"
    assert getattr(rec, "error", None) is not None


def test_label_update_default_label_inconsistent_is_false(cfg: Config) -> None:
    """Sanity: on the happy path, `label_inconsistent` is False."""
    gh = FakeGh.make()
    runner = FakeRunner(stdout="VERDICT: PASS\nREASON: ok\n")
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()
    result = validator.run(cfg, 50, "RUNLI2", gh=gh, runner=runner, git=git, subprocess_mod=sp)
    assert result.outcome == "VERDICT_POSTED"
    assert result.label_inconsistent is False


# ---------------------------------------------------------------------
# Cost ledger wiring (regression for cost_ledger.jsonl-stays-empty bug)
# ---------------------------------------------------------------------


def test_run_records_cost_ledger_entry_on_verdict_posted(cfg: Config) -> None:
    """Happy path: critic runs, verdict posts, cost.record fires once with
    role='validator_primary' (Phase M Step M4: legacy ``validator`` tag
    was renamed when the split-critic dispatch landed; single-critic
    mode here because DEEPSEEK_API_KEY is absent in test env)."""
    gh = FakeGh.make()
    runner = FakeRunner(stdout="VERDICT: PASS\nREASON: ok\n")
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()
    cost = FakeCostLedger()

    result = validator.run(
        cfg, 50, "RVCOST", gh=gh, runner=runner, git=git, subprocess_mod=sp, cost_ledger=cost
    )

    assert result.outcome == "VERDICT_POSTED"
    assert len(cost.records) == 1
    rec = cost.records[0]
    assert rec["role"] == "validator_primary"
    assert rec["run_id"] == "RVCOST"
    assert rec["usage"]["input_tokens"] == 100
    assert rec["usage"]["output_tokens"] == 20


def test_run_records_cost_ledger_entry_even_on_subprocess_fail(cfg: Config) -> None:
    """Cost record lands BEFORE the subprocess-fail branch."""
    gh = FakeGh.make()
    runner = FakeRunner(stdout="", exit_code=1)
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()
    cost = FakeCostLedger()

    result = validator.run(
        cfg, 50, "RVSUB", gh=gh, runner=runner, git=git, subprocess_mod=sp, cost_ledger=cost
    )
    assert result.outcome == "SUBPROCESS_FAIL"
    assert len(cost.records) == 1
    # Phase M Step M4: primary slot tag.
    assert cost.records[0]["role"] == "validator_primary"


def test_run_skips_cost_record_when_token_usage_is_none(cfg: Config) -> None:
    """If the runner reports `token_usage=None`, cost.record is not called."""
    gh = FakeGh.make()
    runner = FakeRunner(stdout="VERDICT: PASS\nREASON: ok\n", clear_token_usage=True)
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()
    cost = FakeCostLedger()

    validator.run(
        cfg, 50, "RVNULL", gh=gh, runner=runner, git=git, subprocess_mod=sp, cost_ledger=cost
    )
    assert cost.records == []


def test_run_forwards_iteration_id_to_cost_ledger(cfg: Config) -> None:
    """F2 regression: the REAL validator workflow must forward its
    ``iteration_id=`` kwarg into ``cost_ledger.record(...)``. The
    iteration_id-propagation seam test only exercises a monkeypatched
    dispatch shim; this guard catches a future refactor that drops the
    ``iteration_id=`` kwarg from validator's own ``cost_ledger.record``
    call site.
    """
    gh = FakeGh.make()
    runner = FakeRunner(stdout="VERDICT: PASS\nREASON: ok\n")
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()
    cost = FakeCostLedger()

    validator.run(
        cfg,
        50,
        "RVITER",
        gh=gh,
        runner=runner,
        git=git,
        subprocess_mod=sp,
        cost_ledger=cost,
        iteration_id=42,
    )

    assert len(cost.records) == 1
    assert cost.records[0]["iteration_id"] == 42


def test_run_forwards_iteration_id_to_run_dir(cfg: Config) -> None:
    """F2 regression: the REAL validator workflow must also forward
    ``iteration_id=`` into ``run_dir.init(...)``. Reading the real
    meta.json catches a refactor that drops the kwarg from the
    ``run_dir.init`` call site as well.
    """
    gh = FakeGh.make()
    runner = FakeRunner(stdout="VERDICT: PASS\nREASON: ok\n")
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()
    validator.run(
        cfg,
        50,
        "RVITERMETA",
        gh=gh,
        runner=runner,
        git=git,
        subprocess_mod=sp,
        iteration_id=13,
    )
    meta_path = cfg.runs_dir / "RVITERMETA" / "meta.json"
    assert meta_path.exists()
    import json as _json

    meta = _json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["iteration_id"] == 13


# ---------------------------------------------------------------------
# H2: role_attempts increments on subprocess-fail + parse-fail paths
# ---------------------------------------------------------------------


def _validator_subprocess_fail_runner() -> FakeRunner:
    return FakeRunner(stdout="", exit_code=1)


def _validator_parse_fail_runner() -> FakeRunner:
    return FakeRunner(stdout="random text with no verdict line")


@pytest.mark.parametrize(
    "runner_factory",
    [_validator_subprocess_fail_runner, _validator_parse_fail_runner],
    ids=["subprocess_fail", "parse_fail"],
)
def test_run_increments_role_attempts_on_failure_path(
    cfg: Config, tmp_path: Path, runner_factory: Any
) -> None:
    """Both parse-failure (canonical "could not parse validator output"
    NEEDS_FIX) AND subprocess-failure (exit_code != 0) paths bump
    ``role_attempts(linked_issue, 'validator')`` so recovery sweep case
    5 sees the count rise. The key MUST be the LINKED ISSUE (42), not
    the PR (50).
    """
    gh = FakeGh.make()  # linked issue = 42 by default
    runner = runner_factory()
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()
    with State(tmp_path / "vstate.db") as s:
        validator.run(
            cfg,
            50,
            "RVRA1",
            gh=gh,
            runner=runner,
            git=git,
            subprocess_mod=sp,
            state=s,
        )
        # Keyed by the LINKED ISSUE (42), not the PR (50).
        count, _ts = s.role_attempts(42, "validator")
        assert count == 1
        # PR number must NOT carry a role_attempts row.
        count_pr, _ = s.role_attempts(50, "validator")
        assert count_pr == 0


def test_run_does_not_increment_role_attempts_on_clean_pass(cfg: Config, tmp_path: Path) -> None:
    """Symmetry: a clean PASS verdict must NOT bump the counter --
    otherwise the DLQ guard would fire on healthy PRs."""
    gh = FakeGh.make()
    runner = FakeRunner(stdout="VERDICT: PASS\nREASON: gates green\n")
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()
    with State(tmp_path / "vstate.db") as s:
        validator.run(
            cfg,
            50,
            "RVRA3",
            gh=gh,
            runner=runner,
            git=git,
            subprocess_mod=sp,
            state=s,
        )
        count, ts = s.role_attempts(42, "validator")
        assert count == 0
        assert ts is None


def test_run_does_not_increment_role_attempts_on_model_provided_needs_fix(
    cfg: Config, tmp_path: Path
) -> None:
    """A deliberate NEEDS_FIX verdict with a model-provided REASON must
    NOT bump the counter."""
    gh = FakeGh.make()
    runner = FakeRunner(stdout="VERDICT: NEEDS_FIX\nREASON: pytest red on add(0,0)\n")
    git = FakeGit(clone_layout=_governance_layout())
    sp = FakeSubprocess()
    with State(tmp_path / "vstate.db") as s:
        validator.run(
            cfg,
            50,
            "RVRA4",
            gh=gh,
            runner=runner,
            git=git,
            subprocess_mod=sp,
            state=s,
        )
        count, _ts = s.role_attempts(42, "validator")
        assert count == 0


# ---------------------------------------------------------------------
# H1 run-dir integration (master_plan.md:146-158)
#
# The schema regressions for validator's RunDir artifacts -- including
# the CI_PENDING_NOOP early-exit case -- live in
# tests/test_run_dir_schema.py. Workflow-layer assertions are kept here
# only for paths not covered there.
# ---------------------------------------------------------------------


# ---------------------------------------------------------------------
# Phase 1.6 P1: MISSION-named artifact pre-flight
# ---------------------------------------------------------------------


def _preflight_governance_layout() -> dict[str, str]:
    """A clone layout whose MISSION + CLAUDE name a dedicated test for HI-5.

    The factory's pre-flight should:
      1. Parse MISSION's "A dedicated test" phrasing
      2. Correlate via CLAUDE's ``covers HI-5`` line
      3. Resolve the artifact value to ``tests/test_hi5_identity.py``
    Whether the PR is then rejected depends on whether the artifact is
    present in the diff or tree -- that's controlled per-test.
    """
    return {
        "MISSION.md": (
            "# Mission\n\n"
            "## Hard invariants\n\n"
            "- HI-5: identity invariants.\n"
            "  A dedicated test asserts these identity equalities.\n"
        ),
        "FACTORY_RULES.md": "# Rules\n",
        "CLAUDE.md": (
            _GATE_CLAUDE_MD
            + "\n"
            + "## Module + test layout\n\n"
            + "- `tests/test_hi5_identity.py` -- covers HI-5; identity assertions only.\n"
        ),
    }


def test_preflight_missing_artifact_routes_to_needs_fix_without_invoking_critic(
    cfg: Config, tmp_path: Path
) -> None:
    """Phase 1.6 P1 happy-rejection: PR cites HI-5 but lacks the dedicated test.

    Asserts ALL load-bearing invariants in one test:
      - outcome == "MISSING_NAMED_ARTIFACT"
      - verdict.outcome == "NEEDS_FIX" (per D1, not REJECT)
      - critic subprocess NEVER invoked (runner.calls empty)
      - gate loop NEVER ran (no gate commands appeared in sp.calls)
      - comment posted with the artifact details bullet
      - factory:needs-fix added, factory:needs-review removed
      - state.role_attempts(linked_issue, "validator") bumped exactly once

    The linked issue cites HI-5 -- post-#152 the pre-flight only
    enforces a MISSION artifact when the issue declares the HI it
    belongs to (``scope_to_cited_his``). An issue that names no HI would
    fail-open past the artifact check entirely.
    """
    gh = FakeGh.make(issue_body="Add HI-5 coverage: the dedicated identity test.")
    runner = FakeRunner()
    git = FakeGit(
        clone_layout=_preflight_governance_layout(),
        # Diff and tree both lack the named test file:
        diff_name_only_result=["src/lib.py"],
        tree_files_result=["src/lib.py", "README.md"],
    )
    sp = FakeSubprocess()

    with State(tmp_path / "preflight.db") as s:
        result = validator.run(
            cfg, 50, "RUNP1", gh=gh, runner=runner, git=git, subprocess_mod=sp, state=s
        )

        assert result.outcome == "MISSING_NAMED_ARTIFACT"
        assert result.verdict is not None
        assert result.verdict.outcome == "NEEDS_FIX"
        assert "tests/test_hi5_identity.py" in result.reason
        # Holdout-invariant guarantee: the critic was NEVER invoked.
        assert runner.calls == []
        # Gate loop never ran: none of the gate commands appear in the
        # subprocess calls (only the git fetch/checkout from
        # _checkout_pr_head should be visible).
        gate_calls = [
            c
            for c in sp.calls
            if c and c[0] != "git"  # gate cmds aren't `git ...`
        ]
        assert gate_calls == []
        # Comment posted with the artifact details bullet.
        assert len(gh.comments_posted) == 1
        body = gh.comments_posted[0][2]
        assert "MISSION-named artifact(s)" in body
        assert "tests/test_hi5_identity.py" in body
        assert "Missing artifact details" in body
        assert "HI-5" in body
        # Label transition: needs-fix added, needs-review removed.
        label_pairs = _label_pairs(gh.label_ops)
        assert ("add", "factory:needs-fix") in label_pairs
        assert ("remove", "factory:needs-review") in label_pairs
        # role_attempts bumped exactly once for the linked issue.
        linked_issue = gh.pr_views[50]["closingIssuesReferences"][0]["number"]
        count, _last = s.role_attempts(linked_issue, "validator")
        assert count == 1


def test_preflight_artifact_present_in_diff_does_not_reject(cfg: Config) -> None:
    """When the PR diff contains the named test, pre-flight does NOT fire.

    Confirms the pre-flight is not a false-positive trap: a coder that
    DOES add the named artifact must proceed to gates + critic. The
    issue cites HI-5 so the artifact IS in scope -- the reason it does
    not reject is genuinely "artifact present", not "out of scope".
    """
    gh = FakeGh.make(issue_body="Add HI-5 coverage: the dedicated identity test.")
    runner = FakeRunner(stdout="VERDICT: PASS\nREASON: ok\n")
    git = FakeGit(
        clone_layout=_preflight_governance_layout(),
        diff_name_only_result=["tests/test_hi5_identity.py", "src/lib.py"],
        tree_files_result=["src/lib.py", "tests/test_hi5_identity.py"],
    )
    sp = FakeSubprocess()
    result = validator.run(cfg, 50, "RUNOK", gh=gh, runner=runner, git=git, subprocess_mod=sp)
    assert result.outcome == "VERDICT_POSTED"
    assert runner.calls != []  # critic DID run


def test_preflight_fail_open_when_mission_md_missing(cfg: Config) -> None:
    """No MISSION.md in clone -> pre-flight skipped, gates + critic run normally."""
    # Layout has CLAUDE.md (required to parse gates) but NO MISSION.md.
    layout_no_mission = {
        "CLAUDE.md": _GATE_CLAUDE_MD,
    }
    gh = FakeGh.make()
    runner = FakeRunner(stdout="VERDICT: PASS\nREASON: ok\n")
    git = FakeGit(clone_layout=layout_no_mission)
    sp = FakeSubprocess()
    result = validator.run(cfg, 50, "RUNFO1", gh=gh, runner=runner, git=git, subprocess_mod=sp)
    # Fail-open: pre-flight skipped; normal verdict-posted path runs.
    assert result.outcome == "VERDICT_POSTED"
    assert runner.calls != []


def test_preflight_fail_open_when_correlation_drops_artifact(cfg: Config) -> None:
    """MISSION names "a dedicated test" but CLAUDE.md lacks the path.

    Per the false-negative-preferable-to-false-positive trade-off, the
    artifact is dropped and the pre-flight emits NO rejection. The
    normal critic flow runs.
    """
    layout = {
        "MISSION.md": ("## Hard invariants\n\n- HI-9: misc.\n  A dedicated test asserts ...\n"),
        # CLAUDE.md has gates but NO entry naming HI-9 with a path.
        "CLAUDE.md": _GATE_CLAUDE_MD,
    }
    gh = FakeGh.make()
    runner = FakeRunner(stdout="VERDICT: PASS\nREASON: ok\n")
    git = FakeGit(clone_layout=layout)
    sp = FakeSubprocess()
    result = validator.run(cfg, 50, "RUNFO2", gh=gh, runner=runner, git=git, subprocess_mod=sp)
    assert result.outcome == "VERDICT_POSTED"
    assert runner.calls != []


def test_preflight_fail_open_when_tree_files_raises(cfg: Config) -> None:
    """``git.tree_files`` raising ``GitError`` -> pre-flight SKIPS (fail-open)."""
    gh = FakeGh.make()
    runner = FakeRunner(stdout="VERDICT: PASS\nREASON: ok\n")
    git = FakeGit(
        clone_layout=_preflight_governance_layout(),
        tree_files_should_fail=True,
    )
    sp = FakeSubprocess()
    result = validator.run(cfg, 50, "RUNFO3", gh=gh, runner=runner, git=git, subprocess_mod=sp)
    # Pre-flight skipped; normal critic path runs and a verdict posts.
    assert result.outcome == "VERDICT_POSTED"
    assert runner.calls != []


def test_preflight_fail_open_when_merge_base_raises(cfg: Config) -> None:
    """``git.merge_base`` raising ``GitError`` -> pre-flight SKIPS (fail-open)."""
    gh = FakeGh.make()
    runner = FakeRunner(stdout="VERDICT: PASS\nREASON: ok\n")
    git = FakeGit(
        clone_layout=_preflight_governance_layout(),
        merge_base_should_fail=True,
    )
    sp = FakeSubprocess()
    result = validator.run(cfg, 50, "RUNFO4", gh=gh, runner=runner, git=git, subprocess_mod=sp)
    assert result.outcome == "VERDICT_POSTED"
    assert runner.calls != []


# ---------------------------------------------------------------------
# #152: cross-HI scope. The pre-flight must enforce only the artifact(s)
# of the HI(s) the linked ISSUE cites -- not every MISSION artifact.
# ---------------------------------------------------------------------


def _cross_hi_layout() -> dict[str, str]:
    """MISSION names a single artifact, ``st.session_state``, under HI-3.

    HI-2 is a behavioural invariant with NO named artifact. This is the
    minimal reproduction of issue #152: a PR targeting HI-2 must not be
    rejected for missing HI-3's ``st.session_state``.
    """
    return {
        "MISSION.md": (
            "# Mission\n\n"
            "## Hard invariants\n\n"
            "- HI-2: divide-by-zero raises ValueError.\n"
            "- HI-3: UI state. State is held in `st.session_state`.\n"
        ),
        "FACTORY_RULES.md": "# Rules\n",
        "CLAUDE.md": _GATE_CLAUDE_MD,
    }


def test_preflight_does_not_reject_unrelated_hi_artifact(cfg: Config) -> None:
    """#152 regression: an HI-2 task is NOT rejected for missing HI-3 artifact.

    The issue cites HI-2 (test-only divide-by-zero work). MISSION names
    ``st.session_state`` under HI-3, absent from the diff/tree. Before
    the fix the pre-flight demanded it and routed to NEEDS_FIX, looping
    the coder until #56 escalated to needs-human. After the fix the
    artifact is out of scope, the pre-flight does not fire, and the PR
    proceeds to gates + critic.
    """
    gh = FakeGh.make(issue_body="Strengthen divide-by-zero coverage (HI-2). Test-only.")
    runner = FakeRunner(stdout="VERDICT: PASS\nREASON: ok\n")
    git = FakeGit(
        clone_layout=_cross_hi_layout(),
        diff_name_only_result=["tests/test_divide.py"],
        tree_files_result=["src/calc/ops.py", "tests/test_divide.py"],
    )
    sp = FakeSubprocess()
    result = validator.run(cfg, 50, "RUN152A", gh=gh, runner=runner, git=git, subprocess_mod=sp)
    # Pre-flight did NOT fire on the unrelated HI-3 artifact.
    assert result.outcome == "VERDICT_POSTED"
    assert runner.calls != []  # critic ran


def test_preflight_defers_in_scope_content_symbol_to_critic(cfg: Config, tmp_path: Path) -> None:
    """An in-scope CONTENT symbol (``st.session_state``) is NOT rejected by the
    path-based pre-flight -- it's deferred to the critic (which reads the diff).

    Even when the issue cites HI-3 (so ``st.session_state`` is scoped in), the
    pre-flight cannot verify a code symbol from path lists, so it must NOT
    false-reject: the run proceeds past the pre-flight to the gates + critic.
    This is the 2026-06-02 fix -- the path-checked pre-flight escalated the
    single-surface UI #82 twice for "missing st.session_state" (used 38x). The
    #152 scope fix still narrows correctly; FILE artifacts are still enforced
    (covered in test_mission_artifacts).
    """
    gh = FakeGh.make(issue_body="Implement UI state for HI-3 per MISSION.")
    runner = FakeRunner()
    git = FakeGit(
        clone_layout=_cross_hi_layout(),
        diff_name_only_result=["src/calc/ops.py"],
        tree_files_result=["src/calc/ops.py"],
    )
    sp = FakeSubprocess()
    with State(tmp_path / "scope.db") as s:
        result = validator.run(
            cfg, 50, "RUN152B", gh=gh, runner=runner, git=git, subprocess_mod=sp, state=s
        )
    # Pre-flight did NOT reject on the content symbol...
    assert result.outcome != "MISSING_NAMED_ARTIFACT"
    assert "st.session_state" not in (result.reason or "")
    # ...and the run proceeded to the critic (gates always run, then critic).
    assert runner.calls != []  # critic WAS invoked


# ---------------------------------------------------------------------
# Gate-evidence renderer + round trip (Phase CV Step 2)
# ---------------------------------------------------------------------

_PYTEST_RED_STDOUT = (
    "============================= test session starts =============================\n"
    "collected 85 items\n"
    "tests/test_add.py ..F.....F\n"
    "=================================== FAILURES ==================================\n"
    "________________________________ test_add_zero _______________________________\n"
    "    assert add(0, 0) == Decimal('0')\n"
    "E   AssertionError: got float 0.0, expected Decimal('0')\n"
    "=========================== short test summary info ===========================\n"
    "FAILED tests/test_add.py::test_add_zero - AssertionError: expected Decimal\n"
    "FAILED tests/test_add.py::test_add_overflow - OverflowError\n"
    "======================= 2 failed, 83 passed in 4.21s ==========================\n"
)


def test_render_gate_evidence_no_red_gates_returns_empty() -> None:
    """All-green gates render NO evidence section (green verdict emits nothing)."""
    greens = [
        validator.GateOutput(command="uv run pytest -q", stdout="ok", stderr="", exit_code=0),
        validator.GateOutput(command="uv run ruff check .", stdout="", stderr="", exit_code=0),
    ]
    assert validator._render_gate_evidence(greens) == ""


def test_render_gate_evidence_pytest_keeps_short_summary_tail() -> None:
    """The pytest evidence keeps the ``short test summary`` region -- the coder
    needs WHICH tests failed, not the traceback preamble."""
    out = validator.GateOutput(
        command="uv run pytest -q", stdout=_PYTEST_RED_STDOUT, stderr="", exit_code=1
    )
    section = validator._render_gate_evidence([out])
    assert section.startswith(labels.GATE_EVIDENCE_START)
    assert section.rstrip().endswith(labels.GATE_EVIDENCE_END)
    assert "### Gate Evidence (deterministic)" in section
    assert "**Gate:** `uv run pytest -q` (exit_code=1)" in section
    # Short-summary FAILED lines survive; the pre-summary traceback preamble is
    # dropped (region starts at "short test summary").
    assert "FAILED tests/test_add.py::test_add_zero" in section
    assert "FAILED tests/test_add.py::test_add_overflow" in section
    assert "test session starts" not in section


def test_render_gate_evidence_ruff_findings_with_file_line_rule() -> None:
    """Ruff evidence surfaces the findings verbatim (file:line:col: RULE)."""
    ruff_stdout = (
        "src/calc/add.py:12:5: UP007 Use `X | Y` for type annotations\n"
        "src/calc/mul.py:3:1: F401 `os` imported but unused\n"
        "Found 2 errors.\n"
    )
    out = validator.GateOutput(
        command="uv run ruff check .", stdout=ruff_stdout, stderr="", exit_code=1
    )
    section = validator._render_gate_evidence([out])
    assert "src/calc/add.py:12:5: UP007" in section
    assert "src/calc/mul.py:3:1: F401" in section
    assert "(exit_code=1)" in section


def test_render_gate_evidence_caps_lines_per_gate() -> None:
    """A huge failure dump is bounded to the last N lines with a truncation note."""
    big = "\n".join(f"noise line {i}" for i in range(500)) + "\nfinal-marker-line\n"
    out = validator.GateOutput(command="uv run mypy src", stdout=big, stderr="", exit_code=1)
    section = validator._render_gate_evidence([out])
    assert "truncated to last" in section
    # The tail (most recent lines) is kept; the head (line 0) is dropped.
    assert "final-marker-line" in section
    assert "noise line 0" not in section
    # Bounded: far fewer than the 500 input lines.
    assert section.count("noise line ") <= validator._GATE_EVIDENCE_MAX_LINES


def test_format_comment_needs_fix_red_gate_appends_evidence_marker_last() -> None:
    """NEEDS_FIX + a red gate -> evidence section present, idempotency marker
    STILL last (so ``_already_has_verdict`` greps it next tick)."""
    verdict = Verdict(
        outcome="NEEDS_FIX",
        reason="pytest red",
        raw_output="",
        role="validator",
        run_id="01FMT",
    )
    out = validator.GateOutput(
        command="uv run pytest -q", stdout=_PYTEST_RED_STDOUT, stderr="", exit_code=1
    )
    head_sha = "deadbeefcafebabe1234"
    body = validator._format_comment(verdict, head_sha, 42, gate_outputs=[out])
    assert labels.GATE_EVIDENCE_START in body
    assert "### Gate Evidence (deterministic)" in body
    assert "FAILED tests/test_add.py::test_add_zero" in body
    # Marker MUST be the last non-blank content.
    assert body.rstrip().endswith(validator.marker_for(head_sha))
    # Evidence sits AFTER the Reason line, BEFORE the marker.
    assert body.index("**Reason:**") < body.index(labels.GATE_EVIDENCE_START)
    assert body.index(labels.GATE_EVIDENCE_END) < body.index(validator.marker_for(head_sha))


def test_format_comment_pass_or_green_renders_no_evidence() -> None:
    """A green-gates PASS emits no evidence section; and even NEEDS_FIX with all
    gates green emits nothing (the section is red-gate-only)."""
    passing = Verdict(
        outcome="PASS", reason="all green", raw_output="", role="validator", run_id="01P"
    )
    green = validator.GateOutput(command="uv run pytest -q", stdout="ok", stderr="", exit_code=0)
    assert labels.GATE_EVIDENCE_START not in validator._format_comment(
        passing, "abc1234def567", 42, gate_outputs=[green]
    )
    nf_green = Verdict(
        outcome="NEEDS_FIX", reason="critic prose", raw_output="", role="validator", run_id="01N"
    )
    assert labels.GATE_EVIDENCE_START not in validator._format_comment(
        nf_green, "abc1234def567", 42, gate_outputs=[green]
    )


def test_render_gate_evidence_renders_all_red_gates_excludes_green() -> None:
    """Multiple simultaneously-red gates: EVERY red gate renders (not just the
    first), and green gates are excluded. Guards against a future refactor that
    renders only ``red[0]`` -- that would pass the all-green / single-red suite
    while silently breaking the "resolve every finding" promise (production PR
    #199 had exactly one remaining red gate hiding behind a green one)."""
    pytest_red = validator.GateOutput(
        command="uv run pytest -q", stdout=_PYTEST_RED_STDOUT, stderr="", exit_code=1
    )
    ruff_red = validator.GateOutput(
        command="uv run ruff check .",
        stdout="src/calc/add.py:12:5: UP007 Use `X | Y` for type annotations\nFound 1 error.\n",
        stderr="",
        exit_code=2,
    )
    green = validator.GateOutput(
        command="uv run mypy src", stdout="Success: no issues found", stderr="", exit_code=0
    )
    section = validator._render_gate_evidence([pytest_red, ruff_red, green])
    # BOTH red gates render -- two distinct **Gate:** blocks.
    assert section.count("**Gate:**") == 2
    assert "**Gate:** `uv run pytest -q` (exit_code=1)" in section
    assert "**Gate:** `uv run ruff check .` (exit_code=2)" in section
    # Each red gate's findings survive.
    assert "FAILED tests/test_add.py::test_add_zero" in section
    assert "src/calc/add.py:12:5: UP007" in section
    # The green gate is excluded entirely (neither its command nor a block).
    assert "uv run mypy src" not in section
    assert "Success: no issues found" not in section


def test_gate_evidence_tail_pytest_no_summary_falls_through_to_plain_tail() -> None:
    """A pytest gate that crashed BEFORE printing the short-summary block (e.g. a
    collection ImportError) has no ``short test summary`` line -- the tail
    extraction must fall through to the plain tail and keep the crash message."""
    crash_stdout = (
        "============================= test session starts =============================\n"
        "collected 0 items / 1 error\n"
        "=================================== ERRORS ====================================\n"
        "___________________ ERROR collecting tests/test_add.py ________________________\n"
        "ImportError: cannot import name 'Decimal' from 'calc.add'\n"
    )
    out = validator.GateOutput(
        command="uv run pytest -q", stdout=crash_stdout, stderr="", exit_code=2
    )
    tail = validator._gate_evidence_tail(out, validator._GATE_EVIDENCE_MAX_LINES)
    # No short-summary region to slice to; the crash message is retained.
    assert "ImportError: cannot import name 'Decimal'" in tail
    assert "ERROR collecting tests/test_add.py" in tail


def test_evidence_fence_widens_past_longest_backtick_run() -> None:
    """The fence must be strictly longer than the longest backtick run in the
    content -- otherwise a ``` inside gate output would prematurely close the
    fence. Confirms the widening branch (the whole reason the helper exists)."""
    content = "before ```` after"  # a run of 4 backticks
    fence = validator._evidence_fence(content)
    assert len(fence) >= 5  # >= longest_run (4) + 1
    assert set(fence) == {"`"}


def test_format_comment_default_gate_outputs_byte_identical() -> None:
    """Omitting ``gate_outputs`` (the other call paths / existing tests) renders
    byte-identically to the pre-Step-2 comment -- no accidental section."""
    verdict = Verdict(
        outcome="NEEDS_FIX", reason="x", raw_output="", role="validator", run_id="01BC"
    )
    without = validator._format_comment(verdict, "abc1234def567", 42)
    explicit_none = validator._format_comment(verdict, "abc1234def567", 42, gate_outputs=None)
    assert without == explicit_none
    assert labels.GATE_EVIDENCE_START not in without


def test_gate_evidence_roundtrip_validator_run_to_coder_fetch(cfg: Config) -> None:
    """Integration round trip THROUGH BOTH production callers (the code-quality
    § producer->consumer wire-shape test):

      producer: ``validator.run`` with a RED pytest gate posts a Dark Factory
                Validation comment carrying the evidence section under the
                stable fences.
      consumer: ``coder._fetch_prior_critic_feedback`` (whose return threads
                verbatim into the fix prompt's ``<critic-feedback>`` block)
                parses THAT comment body and returns a feedback string that
                contains the exact gate command, exit code, and the pytest
                findings -- proving the deterministic evidence reaches the coder.
    """
    from void_furnace.workflows import coder

    gh = FakeGh.make()
    sp = FakeSubprocess(
        overrides={
            "uv run pytest": FakeCompleted(returncode=1, stdout=_PYTEST_RED_STDOUT, stderr="")
        }
    )
    runner = FakeRunner(stdout="VERDICT: NEEDS_FIX\nREASON: pytest is red\n")
    git = FakeGit(clone_layout=_governance_layout())

    result = validator.run(cfg, 50, "RUNEVID", gh=gh, runner=runner, git=git, subprocess_mod=sp)
    assert result.outcome == "VERDICT_POSTED"
    assert result.verdict is not None and result.verdict.outcome == "NEEDS_FIX"

    # --- Producer side: the posted comment carries the evidence section. ---
    assert len(gh.comments_posted) == 1
    body = gh.comments_posted[0][2]
    assert labels.GATE_EVIDENCE_START in body
    assert "### Gate Evidence (deterministic)" in body
    assert "**Gate:** `uv run pytest -q` (exit_code=1)" in body
    assert "FAILED tests/test_add.py::test_add_zero" in body
    # Idempotency marker preserved as the last content.
    assert body.rstrip().endswith(validator.marker_for(gh.pr_views[50]["headRefOid"]))

    # --- Consumer side: the coder's production feedback fetcher round-trips it. ---
    class _CommentOnlyGh:
        def get_pr_comments(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
            return [{"body": body, "createdAt": "2026-07-06T00:00:00Z"}]

    feedback = coder._fetch_prior_critic_feedback(_CommentOnlyGh(), "target/repo", 50)
    assert "VERDICT: NEEDS_FIX" in feedback
    assert "REASON: pytest is red" in feedback
    # The deterministic evidence the critic prose never carried:
    assert "uv run pytest -q" in feedback
    assert "exit_code=1" in feedback
    assert "FAILED tests/test_add.py::test_add_zero" in feedback
