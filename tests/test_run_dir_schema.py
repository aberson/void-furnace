"""End-to-end producer-consumer regression for the run-dir schema (H1).

`tests/test_run_dir.py` unit-tests the RunDir API in isolation. THIS
file drives the actual triage / coder / validator workflows'
``workflows.<role>.run(...)`` production-caller path and asserts the
on-disk layout matches master_plan.md:146-158 EXACTLY for the files the
WORKFLOW writes (meta.json + prompts/<role>.txt). Transcript +
exit_codes are covered separately at the
``subprocess_runner.run_role`` test layer (see
``tests/test_subprocess_runner.py::test_run_role_writes_transcript_and_exit_code_to_run_dir``)
using a real claude-subprocess stub -- mocking that wire at the
workflow layer would let a regression in production ``run_role`` slip
past the FakeRunner stub.

The point is to catch the producer-consumer drift class described in
[`.claude/rules/code-quality.md § Grep all downstream consumers`]: a
silent-wiring regression where the workflow stops calling RunDir
methods would slip past `test_run_dir.py` but fail HERE.

The role subprocesses are mocked at the `subprocess_runner` seam, the
same way other workflow tests do it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from void_furnace.config import Config
from void_furnace.types import RoleResult
from void_furnace.workflows import coder, triage, validator

# ---------------------------------------------------------------------
# Shared fixtures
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


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    c = _config(tmp_path)
    c.ensure_dirs()
    return c


# ---------------------------------------------------------------------
# Triage stubs (mirror tests/test_triage.py production seam)
# ---------------------------------------------------------------------


@dataclass
class FakeGhTriage:
    issues: dict[int, dict[str, Any]] = field(default_factory=dict)
    label_ops: list[tuple[str, str, int, str]] = field(default_factory=list)
    comments: list[tuple[str, int, str]] = field(default_factory=list)
    closed: list[tuple[str, int]] = field(default_factory=list)
    files: dict[str, str] = field(default_factory=dict)

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        return dict(self.issues[number])

    def add_label(self, repo: str, issue_number: int, label: str) -> None:
        self.label_ops.append(("add", repo, issue_number, label))

    def remove_label(self, repo: str, issue_number: int, label: str) -> None:
        self.label_ops.append(("remove", repo, issue_number, label))

    def comment(self, repo: str, issue_number: int, body: str) -> None:
        self.comments.append((repo, issue_number, body))

    def close_issue(self, repo: str, issue_number: int, comment_body: str | None = None) -> None:
        self.closed.append((repo, issue_number))

    def fetch_repo_file(self, repo: str, path: str) -> str:
        return self.files[path]


class FakeRunner:
    """Stub returning a canned envelope inner-result.

    Deliberately does NOT mirror production
    ``subprocess_runner.run_role``'s transcript / exit_code writes via
    the supplied ``run_dir`` handle: those writes are a separate
    contract verified end-to-end at the subprocess_runner test layer.
    Mocking them here would mean a regression in production ``run_role``
    that stops writing transcripts could slip past this file.
    """

    def __init__(self, stdout: str, stderr: str = "") -> None:
        self.stdout = stdout
        self.stderr = stderr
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
        self.calls.append({"role": role, "prompt": prompt, "cwd": cwd, "run_dir": run_dir})
        return RoleResult(
            stdout=self.stdout,
            stderr=self.stderr,
            exit_code=0,
            duration_s=1.23,
            token_usage={
                "input_tokens": 10,
                "output_tokens": 4,
                "cache_read_tokens": 0,
                "source": "claude_json",
            },
            killed=False,
        )


def _make_triage_gh() -> FakeGhTriage:
    return FakeGhTriage(
        issues={
            42: {"number": 42, "title": "t", "body": "do the thing", "labels": [], "state": "open"}
        },
        files={
            "MISSION.md": "# Mission",
            "FACTORY_RULES.md": "# Rules",
        },
    )


# ---------------------------------------------------------------------
# The load-bearing schema test: triage produces all H1 artifacts
# ---------------------------------------------------------------------


def test_triage_workflow_produces_master_plan_layout(cfg: Config) -> None:
    """master_plan.md:146-158 layout, asserted from the production caller.

    Driving triage.run() end-to-end against a mocked subprocess MUST
    materialize the workflow-owned artifacts:

        runs/<run_id>/
          meta.json            <- written by workflow (init + finalize)
          prompts/triage.txt   <- written by workflow (write_prompt)

    The transcript + exit_codes files are written by
    ``subprocess_runner.run_role`` and are covered by the dedicated
    subprocess_runner test that exercises a real stub claude binary.
    """
    gh = _make_triage_gh()
    runner = FakeRunner("VERDICT: ACCEPT\nREASON: derivable", stderr="some-stderr")

    triage.run(cfg, 42, "01HSCHEMA_TRG", gh=gh, runner=runner)

    rd = cfg.runs_dir / "01HSCHEMA_TRG"
    assert rd.is_dir()
    # ---- workflow-owned files (master_plan.md:146-158) ----
    assert (rd / "meta.json").is_file()
    assert (rd / "prompts" / "triage.txt").is_file()


def test_triage_meta_json_schema(cfg: Config) -> None:
    """meta.json must contain the documented start + end fields after a
    full run (NOT just init)."""
    gh = _make_triage_gh()
    runner = FakeRunner("VERDICT: ACCEPT\nREASON: ok")
    triage.run(cfg, 42, "01HSCHEMA_M", gh=gh, runner=runner)

    meta = json.loads((cfg.runs_dir / "01HSCHEMA_M" / "meta.json").read_text(encoding="utf-8"))
    assert meta["run_id"] == "01HSCHEMA_M"
    assert meta["issue_number"] == 42
    assert meta["role"] == "triage"
    assert isinstance(meta["started_at"], str) and meta["started_at"]
    assert isinstance(meta["ended_at"], str) and meta["ended_at"]
    assert meta["exit_code"] == 0
    assert meta["killed"] is False
    assert isinstance(meta["duration_s"], float)


def test_triage_prompt_text_exactly_matches_workflow_prompt(cfg: Config) -> None:
    """prompts/triage.txt is the EXACT prompt sent to the subprocess."""
    gh = _make_triage_gh()
    runner = FakeRunner("VERDICT: ACCEPT\nREASON: ok")
    triage.run(cfg, 42, "01HSCHEMA_P", gh=gh, runner=runner)

    saved_prompt = (cfg.runs_dir / "01HSCHEMA_P" / "prompts" / "triage.txt").read_text(
        encoding="utf-8"
    )
    # The runner captured what was actually sent.
    sent_prompt = runner.calls[0]["prompt"]
    assert saved_prompt == sent_prompt


def test_triage_run_dir_handle_passed_to_runner(cfg: Config) -> None:
    """Producer-consumer link: the workflow MUST pass its RunDir handle
    into `run_role`, otherwise the runner can't write transcripts.

    Regression guard: a future refactor that drops the run_dir kwarg
    from the run_role call fails HERE before falling out at runtime.
    """
    gh = _make_triage_gh()
    runner = FakeRunner("VERDICT: ACCEPT\nREASON: ok")
    triage.run(cfg, 42, "01HSCHEMA_HANDLE", gh=gh, runner=runner)

    assert len(runner.calls) == 1
    passed = runner.calls[0]["run_dir"]
    assert passed is not None
    assert passed.run_id == "01HSCHEMA_HANDLE"


def test_triage_workflow_does_not_write_cost_json(cfg: Config) -> None:
    """Ownership boundary regression: triage workflow MUST NOT create
    cost.json itself (that's cost.py's exclusive domain)."""
    gh = _make_triage_gh()
    runner = FakeRunner("VERDICT: ACCEPT\nREASON: ok")
    triage.run(cfg, 42, "01HSCHEMA_NOCOST", gh=gh, runner=runner)

    # No cost_ledger passed -> no cost.json written by cost.py either.
    rd = cfg.runs_dir / "01HSCHEMA_NOCOST"
    assert not (rd / "cost.json").exists()
    # And the workflow-owned files ARE present.
    assert (rd / "meta.json").exists()


# ---------------------------------------------------------------------
# Cross-workflow coverage: confirm coder + validator also wire the
# schema correctly through the production caller path.
# ---------------------------------------------------------------------


@dataclass
class FakeGhCoder:
    issues: dict[int, dict[str, Any]] = field(default_factory=dict)
    label_ops: list[tuple[str, str, int, str]] = field(default_factory=list)
    comments: list[tuple[str, int, str]] = field(default_factory=list)
    prs_created: list[dict[str, Any]] = field(default_factory=list)
    next_pr_number: int = 101

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        return dict(self.issues[number])

    def add_label(self, repo: str, issue_number: int, label: str) -> None:
        self.label_ops.append(("add", repo, issue_number, label))

    def remove_label(self, repo: str, issue_number: int, label: str) -> None:
        self.label_ops.append(("remove", repo, issue_number, label))

    def comment(self, repo: str, issue_number: int, body: str) -> None:
        self.comments.append((repo, issue_number, body))

    def create_pr(self, repo: str, head: str, base: str, title: str, body: str) -> int:
        n = self.next_pr_number
        self.next_pr_number += 1
        self.prs_created.append({"number": n, "repo": repo, "head": head})
        return n

    def get_pr_for_issue(self, repo: str, issue_number: int) -> dict[str, Any] | None:
        # No existing PR -- coder runs the fresh-PR path. Iteration-2
        # LOW-1: coder workflow re-raises on transient gh failure, so
        # the stub must define this method explicitly.
        return None


@dataclass
class FakeGit:
    clone_layout: dict[str, str] = field(default_factory=dict)
    calls: list[tuple[str, tuple[Any, ...]]] = field(default_factory=list)

    def clone_repo(self, repo: str, dest: Path, *, timeout_s: int = 300) -> None:
        self.calls.append(("clone_repo", (repo, dest)))
        dest.mkdir(parents=True, exist_ok=True)
        for rel, content in self.clone_layout.items():
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

    def head_sha(self, clone: Path, *, timeout_s: int = 30) -> str:
        self.calls.append(("head_sha", (clone,)))
        return "abc123"

    def checkout_new_branch(self, clone: Path, branch: str, *, timeout_s: int = 30) -> None:
        self.calls.append(("checkout_new_branch", (clone, branch)))

    def diff_shortstat_against(
        self, clone: Path, base_sha: str, *, timeout_s: int = 30
    ) -> tuple[int, int]:
        return (10, 2)

    def diff_name_only(self, clone: Path, base_sha: str, *, timeout_s: int = 30) -> list[str]:
        return ["src/x.py"]

    def show_file_at(self, clone: Path, rev: str, path: str, *, timeout_s: int = 30) -> str:
        raise RuntimeError("not used")

    def push_branch(
        self, clone: Path, branch: str, *, remote: str = "origin", timeout_s: int = 120
    ) -> None:
        self.calls.append(("push_branch", (clone, branch)))


class FakeState:
    def increment_fix_attempts(self, issue_number: int, last_pr_number: int | None) -> int:
        return 1

    def get_fix_attempts(self, issue_number: int) -> int:
        return 0


def test_coder_workflow_produces_master_plan_layout(cfg: Config) -> None:
    """Coder integration test mirroring the triage one above. Asserts the
    workflow-owned files (meta.json + prompts/coder.txt) + the coder's
    own ``clone/`` subdir are materialized end-to-end."""
    gh = FakeGhCoder(
        issues={
            42: {
                "number": 42,
                "title": "do X",
                "body": "implement X",
                "labels": [],
                "state": "open",
            }
        }
    )
    runner = FakeRunner("coder-said-ok", stderr="coder-stderr")
    git = FakeGit(
        clone_layout={
            "MISSION.md": "# Mission",
            "FACTORY_RULES.md": "# Rules",
            "CLAUDE.md": "# CLAUDE",
            "pyproject.toml": '[project]\nname = "calc"\nversion = "0.1"\n',
        }
    )

    coder.run(cfg, 42, "01HSCHEMA_CDR", gh=gh, runner=runner, state=FakeState(), git=git)

    rd = cfg.runs_dir / "01HSCHEMA_CDR"
    # Workflow-owned files.
    assert (rd / "meta.json").is_file()
    assert (rd / "prompts" / "coder.txt").is_file()
    # Layout-specific: coder owns clone/ -- the canonical run dir layout.
    assert (rd / "clone").is_dir()
    # meta.json role field reflects the workflow.
    meta = json.loads((rd / "meta.json").read_text(encoding="utf-8"))
    assert meta["role"] == "coder"
    assert meta["issue_number"] == 42


@dataclass
class FakeGhValidator:
    """Validator gh stub: minimal surface for the happy/VERDICT_POSTED path."""

    head_sha: str = "deadbeefcafebabe1234567890abcdef12345678"

    def get_pr_view(self, repo: str, pr_number: int) -> dict[str, Any]:
        return {
            "number": pr_number,
            "headRefOid": self.head_sha,
            "closingIssuesReferences": [{"number": 42}],
            "body": "## PR",
            "title": "T",
            "labels": [{"name": "factory:needs-review"}],
        }

    def get_pr_comments(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        return []

    def get_pr_checks(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        return [{"name": "ci", "status": "completed", "conclusion": "success"}]

    def get_pr_diff(self, repo: str, pr_number: int) -> str:
        return ""

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        return {"number": number, "body": "spec", "labels": []}

    def add_label(self, repo: str, issue_number: int, label: str) -> None:
        return None

    def remove_label(self, repo: str, issue_number: int, label: str) -> None:
        return None

    def comment(self, repo: str, issue_number: int, body: str) -> None:
        return None


class _NoopSubprocess:
    """Minimal subprocess stub that always succeeds with empty output --
    sufficient for the validator's gate-runs in this schema test, since
    we're asserting on schema layout, not on gate semantics."""

    def run(
        self,
        args: list[str],
        capture_output: bool = False,
        text: bool = False,
        shell: bool = False,
        cwd: str | None = None,
        timeout: int | None = None,
    ) -> Any:
        class _C:
            returncode = 0
            stdout = ""
            stderr = ""

        return _C()


def test_validator_workflow_produces_master_plan_layout(cfg: Config) -> None:
    """Validator schema regression: VERDICT_POSTED happy path materializes
    the workflow-owned files end-to-end.

    The ``_GATE_CLAUDE_MD`` here is identical to what
    ``tests/test_validator.py`` uses so the gate parser actually finds
    six commands -- otherwise the run would route to GATE_RUN_FAIL.
    """
    claude_md = (
        "# CLAUDE.md\n\n"
        "## Gate commands\n"
        "1. `uv sync`\n"
        "2. `uv run pytest -q`\n"
        "3. `uv run ruff check .`\n"
        "4. `uv run ruff format --check .`\n"
        "5. `uv run mypy src`\n"
        "6. `bash scripts/ui-smoke.sh`\n"
    )
    gh = FakeGhValidator()
    runner = FakeRunner("VERDICT: PASS\nREASON: ok")
    git = FakeGit(clone_layout={"CLAUDE.md": claude_md})
    sp = _NoopSubprocess()

    validator.run(cfg, 50, "01HSCHEMA_VAL", gh=gh, runner=runner, git=git, subprocess_mod=sp)

    rd = cfg.runs_dir / "01HSCHEMA_VAL"
    # Workflow-owned files.
    assert (rd / "meta.json").is_file()
    assert (rd / "prompts" / "validator.txt").is_file()
    meta = json.loads((rd / "meta.json").read_text(encoding="utf-8"))
    assert meta["role"] == "validator"
    # ended_at is populated on the happy path.
    assert meta["ended_at"] is not None
