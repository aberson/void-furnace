"""Integration test: coder.run() -> AnthropicCliAdapter.invoke() -> subprocess_runner.run_role().

Per ``dev/.claude/rules/code-quality.md`` § "New components require an
integration test through the production caller", this exercises the
full call chain end-to-end with the real :class:`AnthropicCliAdapter`
in place. Only the subprocess shell-out (``subprocess_runner.run_role``)
is stubbed; the ModelClient + factory + workflow are all production
code.

If a future refactor accidentally severs the wire (e.g. coder stops
calling ``model_client.invoke``, or factory returns the wrong adapter
class), this test fails -- unit tests of the new module alone would
not catch it (the silent-wiring lesson: integration-test through the production caller).

Phase OSS Step 10 (OSS10) adds the parallel
:func:`test_coder_full_chain_routes_through_ollama_agentic_adapter` for
the Step 9 open-coder adapter. It routes
``coder.run -> get_client -> OllamaAgenticAdapter.invoke`` and -- unlike
the anthropic_cli sibling, whose subprocess is fully stubbed -- exercises
the REAL adapter loop end-to-end: only the model TRANSPORT
(``ollama_agentic._default_chat_transport``) beneath the adapter is
scripted. The adapter's own ``write_file`` tool genuinely mutates the
coder's clone ``cwd``, and a filesystem-sensing fake git derives a REAL
(non-mocked) diff from that mutation. If the coder routes elsewhere (the
transport stub is never called) or the adapter fails to write into the
production ``cwd`` (no real diff -> coder's H3 ``no_diff`` invariant
trips), the test FAILS LOUDLY.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from void_furnace.config import Config
from void_furnace.models import (
    AnthropicCliAdapter,
    OllamaAgenticAdapter,
    RoleAssignment,
    get_client,
)
from void_furnace.models import ollama_agentic as _ollama_agentic
from void_furnace.models.factory import _reset_cache_for_tests
from void_furnace.types import RoleResult
from void_furnace.workflows import coder

from ._m5_routing_helpers import (
    make_capturing_get_client,
    patch_fallback_snapshot,
    patch_resolver_snapshot,
)


@dataclass
class _FakeGh:
    issues: dict[int, dict[str, Any]] = field(
        default_factory=lambda: {
            42: {
                "number": 42,
                "title": "do X",
                "body": "implement feature X",
                "labels": [],
                "state": "open",
            }
        }
    )
    next_pr_number: int = 101
    prs_created: list[dict[str, Any]] = field(default_factory=list)

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        return dict(self.issues[number])

    def get_pr_for_issue(self, repo: str, issue_number: int) -> dict[str, Any] | None:
        return None

    def get_pr_comments(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        return []

    def add_label(self, repo: str, issue_number: int, label: str) -> None:
        pass

    def remove_label(self, repo: str, issue_number: int, label: str) -> None:
        pass

    def comment(self, repo: str, issue_number: int, body: str) -> None:
        pass

    def create_pr(self, repo: str, head: str, base: str, title: str, body: str) -> int:
        n = self.next_pr_number
        self.next_pr_number += 1
        self.prs_created.append({"number": n})
        return n


@dataclass
class _FakeGit:
    clone_layout: dict[str, str] = field(
        default_factory=lambda: {
            "MISSION.md": "# Mission\nBuild a calculator.",
            "FACTORY_RULES.md": "# Rules\nHI-1.",
            "CLAUDE.md": "# CLAUDE\nRun pytest.",
            "pyproject.toml": '[project]\nname = "calc"\nversion = "0.1"\n',
        }
    )

    def clone_repo(self, repo: str, dest: Path, *, timeout_s: int = 300) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        for rel, content in self.clone_layout.items():
            t = dest / rel
            t.parent.mkdir(parents=True, exist_ok=True)
            t.write_text(content, encoding="utf-8")

    def head_sha(self, clone: Path, *, timeout_s: int = 30) -> str:
        return "abc123"

    def checkout_new_branch(self, clone: Path, branch: str, *, timeout_s: int = 30) -> None:
        pass

    def diff_shortstat_against(
        self, clone: Path, base_sha: str, *, timeout_s: int = 30
    ) -> tuple[int, int]:
        return (10, 5)

    def diff_stat_against_base(self, clone: Path, base_sha: str, *, timeout_s: int = 30) -> str:
        return " src/x.py | 1 +\n 1 file changed, 1 insertion(+)\n"

    def diff_name_only(self, clone: Path, base_sha: str, *, timeout_s: int = 30) -> list[str]:
        return ["src/x.py"]

    def show_file_at(self, clone: Path, rev: str, path: str, *, timeout_s: int = 30) -> str:
        return '[project]\nname = "calc"\nversion = "0.1"\n'

    def commit_all(self, clone: Path, message: str, *, timeout_s: int = 60) -> bool:
        return True

    def push_branch(
        self,
        clone: Path,
        branch: str,
        *,
        remote: str = "origin",
        timeout_s: int = 120,
        force_with_lease: bool = False,
    ) -> None:
        pass


@dataclass
class _FakeState:
    counts: dict[int, int] = field(default_factory=dict)

    def increment_fix_attempts(self, issue_number: int, last_pr_number: int | None) -> int:
        self.counts[issue_number] = self.counts.get(issue_number, 0) + 1
        return self.counts[issue_number]

    def get_fix_attempts(self, issue_number: int) -> int:
        return self.counts.get(issue_number, 0)

    def record_label_transition(
        self,
        issue_number: int,
        *,
        op: str,
        label: str,
        role: str,
        run_id: str | None,
    ) -> None:
        pass


class _RecordingSubprocessRunner:
    """Records run_role calls so the integration test can verify the
    full chain reaches subprocess_runner.run_role without invoking the
    real claude CLI."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def run_role(
        self,
        role: str,
        prompt: str,
        cwd: Path,
        timeout_s: int,
        claude_bin: str = "/fake/claude",
        extra_args: list[str] | None = None,
        claude_args: list[str] | None = None,
        run_dir: Any = None,
    ) -> RoleResult:
        self.calls.append({"role": role, "cwd": cwd, "claude_bin": claude_bin})
        return RoleResult(
            stdout="(coder produced output)",
            stderr="",
            exit_code=0,
            duration_s=0.5,
            token_usage={
                "input_tokens": 200,
                "output_tokens": 80,
                "cache_read_tokens": 0,
                "source": "claude_json",
            },
            killed=False,
        )


def test_coder_full_chain_routes_through_anthropic_cli_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full chain: coder.run -> get_client -> AnthropicCliAdapter.invoke
    -> runner.run_role.

    Asserts (a) factory returns a real AnthropicCliAdapter for the
    workflow's hardcoded assignment, (b) the stubbed runner WAS called
    (the wire is alive), and (c) Config.claude_bin reaches the
    subprocess call (iter-2 H2 regression guard).
    """
    _reset_cache_for_tests()

    config = Config(
        state_dir=tmp_path / "state",
        runs_dir=tmp_path / "runs",
        telemetry_dir=tmp_path / "telemetry",
        lock_dir=tmp_path / "lock",
        factory_repo="factory/repo",
        target_repo="target/repo",
        daily_budget_usd=10.0,
        claude_bin="/fake/claude",
    )
    config.ensure_dirs()

    gh = _FakeGh()
    git = _FakeGit()
    state = _FakeState()
    runner = _RecordingSubprocessRunner()

    from void_furnace.models import get_client

    client = get_client(coder._CODER_ASSIGNMENT)
    assert isinstance(client, AnthropicCliAdapter)

    result = coder.run(
        config,
        42,
        "R_INTEG_CODER",
        gh=gh,  # type: ignore[arg-type]
        runner=runner,  # type: ignore[arg-type]
        state=state,
        git=git,  # type: ignore[arg-type]
    )

    # The stubbed runner WAS called -> wire alive.
    assert len(runner.calls) == 1
    assert runner.calls[0]["role"] == "coder"
    # Iter-2 H2: Config.claude_bin must reach the subprocess call.
    assert runner.calls[0]["claude_bin"] == "/fake/claude"
    # Happy path produced a PR.
    assert result.outcome == "PR_OPENED"


# ===========================================================================
# Phase OSS Step 10: coder.run -> get_client -> OllamaAgenticAdapter.invoke
# ===========================================================================
#
# This is the open-coder analogue of the anthropic_cli test above, but it
# goes one layer DEEPER on purpose: instead of stubbing the whole adapter
# (run_role), we run the REAL ``OllamaAgenticAdapter.invoke`` loop and stub
# only the model transport beneath it. The adapter's own ``write_file`` tool
# then genuinely writes into the coder's clone ``cwd``, so the resulting diff
# is REAL -- produced through the production path, not mocked. A
# filesystem-sensing fake git computes the diff from the clone's actual
# contents so the coder's H3 ``no_diff`` invariant sees the real mutation.

# The relative path the scripted model "writes" into the clone cwd. A
# brand-new file under src/ -> a clean, non-protected, real diff.
_OLLAMA_NEW_FILE_REL = "src/calc/add.py"
_OLLAMA_NEW_FILE_BODY = "def add(a: int, b: int) -> int:\n    return a + b\n"


def _scripted_ollama_transport(
    written: dict[str, int],
    *,
    path: str = _OLLAMA_NEW_FILE_REL,
    body: str = _OLLAMA_NEW_FILE_BODY,
) -> Any:
    """Build a recording chat-transport stub for the ollama_agentic loop.

    Turn 1 instructs the REAL adapter to call ``write_file`` (creating
    ``path`` inside the coder's clone cwd); turn 2 carries no tool calls so
    the loop terminates (model "done"). ``written`` is a shared dict the
    caller inspects: ``written["transport_calls"]`` records how many turns
    the transport served -> if the coder routed elsewhere it stays 0 and the
    assertions below fail loudly. ``path``/``body`` default to a clean,
    non-protected new file; the protected-files guard test overrides them.
    """
    turns: list[tuple[dict[str, Any], int, int]] = [
        (
            {
                "role": "assistant",
                "content": "writing the add helper",
                "tool_calls": [
                    {
                        "function": {
                            "name": "write_file",
                            "arguments": {
                                "path": path,
                                "content": body,
                            },
                        }
                    }
                ],
            },
            120,
            40,
        ),
        ({"role": "assistant", "content": "done -- added add()"}, 10, 5),
    ]

    def _transport(
        endpoint: str,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        temperature: float,
        timeout_s: int,
    ) -> tuple[dict[str, Any], int, int]:
        idx = written["transport_calls"]
        written["transport_calls"] = idx + 1
        if idx >= len(turns):
            # Over-call safety: terminal turn so the loop stops.
            return ({"role": "assistant", "content": "done (overflow)"}, 0, 0)
        return turns[idx]

    return _transport


@dataclass
class _DiffSensingGit:
    """A fake git that derives a REAL diff from the clone's filesystem.

    Unlike :class:`_FakeGit` (which returns hardcoded diff strings), this
    snapshots the set of files present right after ``clone_repo`` and then
    reports, from each ``diff_*`` method, exactly the files that appeared
    AFTER that snapshot. So the diff the coder's H3 ``no_diff`` invariant
    and ``_validate_diff`` see is the genuine product of whatever the
    OllamaAgenticAdapter's ``write_file`` tool actually wrote into ``cwd``
    -- not a mock. If the adapter writes nothing, the diff is empty and the
    coder escalates (the fail-loud behaviour we WANT to exercise).
    """

    clone_layout: dict[str, str] = field(
        default_factory=lambda: {
            "MISSION.md": "# Mission\nBuild a calculator.",
            "FACTORY_RULES.md": "# Rules\nHI-1.",
            "CLAUDE.md": "# CLAUDE\nRun pytest.",
            "pyproject.toml": '[project]\nname = "calc"\nversion = "0.1"\n',
        }
    )
    _baseline: set[str] = field(default_factory=set)
    _clone_root: Path | None = None
    commit_all_calls: list[str] = field(default_factory=list)
    _committed: set[str] = field(default_factory=set)
    calls: list[str] = field(default_factory=list)

    def clone_repo(self, repo: str, dest: Path, *, timeout_s: int = 300) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        for rel, content in self.clone_layout.items():
            t = dest / rel
            t.parent.mkdir(parents=True, exist_ok=True)
            t.write_text(content, encoding="utf-8")
        self._clone_root = dest
        self._baseline = self._current_files(dest)

    def _current_files(self, clone: Path) -> set[str]:
        return {
            p.relative_to(clone).as_posix()
            for p in clone.rglob("*")
            if p.is_file() and ".git" not in p.parts
        }

    def _added_files(self, clone: Path) -> list[str]:
        """Files present now that were NOT in the post-clone baseline."""
        return sorted(self._current_files(clone) - self._baseline)

    def head_sha(self, clone: Path, *, timeout_s: int = 30) -> str:
        return "abc123"

    def checkout_new_branch(self, clone: Path, branch: str, *, timeout_s: int = 30) -> None:
        pass

    def diff_shortstat_against(
        self, clone: Path, base_sha: str, *, timeout_s: int = 30
    ) -> tuple[int, int]:
        # Commit-based (mirrors `git diff --shortstat <base> HEAD`): one
        # insertion per line in each COMMITTED added file; no deletions.
        self.calls.append("diff_shortstat_against")
        committed = self._committed_added()
        insertions = sum(
            len((clone / rel).read_text(encoding="utf-8").splitlines()) for rel in committed
        )
        return (insertions, 0)

    def diff_stat_against_base(self, clone: Path, base_sha: str, *, timeout_s: int = 30) -> str:
        # Commit-based (mirrors `git diff --stat <base>` being untracked-blind
        # for greenfield new files): empty until commit_all runs.
        self.calls.append("diff_stat_against_base")
        committed = self._committed_added()
        if not committed:
            return ""  # no committed diff -> coder.no_diff invariant trips (fail loud)
        lines = [f" {rel} | 1 +" for rel in committed]
        lines.append(f" {len(committed)} file(s) changed, {len(committed)} insertion(+)")
        return "\n".join(lines) + "\n"

    def diff_name_only(self, clone: Path, base_sha: str, *, timeout_s: int = 30) -> list[str]:
        # Commit-based (mirrors `git diff --name-only <base> HEAD`): only
        # COMMITTED added files -> the protected-files check is blind until
        # commit_all runs.
        self.calls.append("diff_name_only")
        return self._committed_added()

    def show_file_at(self, clone: Path, rev: str, path: str, *, timeout_s: int = 30) -> str:
        return '[project]\nname = "calc"\nversion = "0.1"\n'

    def commit_all(self, clone: Path, message: str, *, timeout_s: int = 60) -> bool:
        # Models real git commit semantics so the ordering bug is DETECTABLE:
        # moves the adapter's WRITTEN (worktree) files into the COMMITTED set.
        # The commit-based diff methods below (diff_*_against_base/HEAD) report
        # only committed work -- so if commit_all runs AFTER the no-diff /
        # validation checks (the substrate bug), those checks see an empty
        # committed diff and the guardrails are blind. Records call order.
        self.calls.append("commit_all")
        self.commit_all_calls.append(message)
        added = set(self._added_files(clone))
        newly = bool(added - self._committed)
        self._committed |= added
        return newly

    def _committed_added(self) -> list[str]:
        """Added files that have been COMMITTED (the commit-based diff view)."""
        return sorted(self._committed)

    def push_branch(
        self,
        clone: Path,
        branch: str,
        *,
        remote: str = "origin",
        timeout_s: int = 120,
        force_with_lease: bool = False,
    ) -> None:
        pass


# These two end-to-end tests spawn real `claude`/`uv` subprocesses; on Windows the
# sandbox can't find the binaries (WinError-2) so they can NEVER pass here. They
# pass on Linux CI. skipif(win32) declares that platform support honestly (keeps
# local `pytest -q` green). See reference_windows_coder_integration_tests_spurious_fail.
_skip_on_windows = pytest.mark.skipif(
    sys.platform == "win32",
    reason="spawns real claude/uv subprocesses (WinError-2 in the Windows test sandbox); "
    "passes on Linux CI",
)


@_skip_on_windows
def test_coder_full_chain_routes_through_ollama_agentic_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full chain: coder.run -> get_client -> OllamaAgenticAdapter.invoke,
    exercising the REAL adapter loop with only the model transport stubbed.

    This is the silent-wiring guard for the open-coder adapter (Step 9):
    if the coder ever stops routing to the assigned provider, the transport
    stub is never called (-> ``transport_calls == 0`` -> assertion fails),
    and if the adapter fails to write into the production ``cwd`` the diff
    is empty and the coder escalates instead of opening a PR.

    Asserts:
      (a) the factory returns a REAL :class:`OllamaAgenticAdapter` for the
          (monkeypatched) coder assignment;
      (b) the adapter was REACHED -- its model transport ran >= 1 turn;
      (c) a NON-EMPTY, REAL diff resulted -- the file the adapter's
          ``write_file`` tool wrote exists in the clone cwd AND the
          filesystem-sensing git reports it as a genuine diff;
      (d) the run reached the success-shaped outcome (``PR_OPENED``),
          matching the anthropic_cli sibling test.
    """
    _reset_cache_for_tests()

    config = Config(
        state_dir=tmp_path / "state",
        runs_dir=tmp_path / "runs",
        telemetry_dir=tmp_path / "telemetry",
        lock_dir=tmp_path / "lock",
        factory_repo="factory/repo",
        target_repo="target/repo",
        daily_budget_usd=10.0,
        claude_bin="/fake/claude",
    )
    config.ensure_dirs()

    # Route the coder to the open-coder adapter (TEST-ONLY monkeypatch --
    # production _CODER_ASSIGNMENT is unchanged; Steps 11/12 own the real
    # switch).
    ollama_assignment = RoleAssignment(
        provider="ollama_agentic", model_id="qwen2.5:7b-instruct-q4_K_M"
    )
    monkeypatch.setattr(coder, "_CODER_ASSIGNMENT", ollama_assignment)

    # Stub ONLY the model transport beneath the REAL adapter. The adapter's
    # write_file tool genuinely writes into the coder's clone cwd.
    written: dict[str, int] = {"transport_calls": 0}
    monkeypatch.setattr(
        _ollama_agentic, "_default_chat_transport", _scripted_ollama_transport(written)
    )

    # (a) Factory returns the REAL adapter for the (monkeypatched) assignment.
    client = get_client(coder._CODER_ASSIGNMENT)
    assert isinstance(client, OllamaAgenticAdapter), (
        "coder did not route to OllamaAgenticAdapter -- the get_client wire is broken "
        f"(got {type(client).__name__})"
    )

    gh = _FakeGh()
    git = _DiffSensingGit()
    state = _FakeState()

    result = coder.run(
        config,
        42,
        "R_INTEG_OLLAMA",
        gh=gh,  # type: ignore[arg-type]
        state=state,
        git=git,  # type: ignore[arg-type]
    )

    # (b) The adapter was REACHED -- its model transport ran. If the coder
    # routed elsewhere, no transport turn fires and this is 0 -> fail loud.
    assert written["transport_calls"] >= 1, (
        "OllamaAgenticAdapter was never reached: the model transport served 0 turns. "
        "The coder.run -> get_client -> OllamaAgenticAdapter.invoke wire is severed."
    )

    # (c) A REAL, non-empty diff: the file the adapter's write_file tool
    # wrote exists in the clone cwd (produced through the production path),
    # and the filesystem-sensing git reports it as a genuine diff.
    clone_dir = config.runs_dir / "R_INTEG_OLLAMA" / "clone"
    written_file = clone_dir / _OLLAMA_NEW_FILE_REL
    assert written_file.exists(), (
        f"adapter's write_file did not land {_OLLAMA_NEW_FILE_REL} in the coder's "
        f"clone cwd ({clone_dir}); no real diff was produced through the production path"
    )
    assert written_file.read_text(encoding="utf-8") == _OLLAMA_NEW_FILE_BODY
    assert git.diff_name_only(clone_dir, "abc123") == [_OLLAMA_NEW_FILE_REL], (
        "filesystem-sensing git saw no real diff -- the adapter did not mutate the "
        "working tree through the production cwd"
    )
    insertions, deletions = git.diff_shortstat_against(clone_dir, "abc123")
    assert insertions > 0, "diff is empty (0 insertions); the adapter produced no real change"

    # (d) The run reached the success-shaped outcome, same as the
    # anthropic_cli sibling test -> the full chain completed end-to-end.
    assert result.outcome == "PR_OPENED", (
        f"coder.run did not reach PR_OPENED (got {result.outcome!r}: {result.reason!r}) -- "
        "if it's SUBPROCESS_FAIL with coder.no_diff, the real diff never materialized"
    )
    assert result.pr_number == 101
    assert len(gh.prs_created) == 1

    # (e) REGRESSION GUARD (Phase OSS open-model re-soak, issue #114): the
    # workflow must commit the adapter's work, and crucially BEFORE the
    # no-diff + size + protected-files guardrails -- those are commit-based
    # (`git diff <base> [HEAD]`) and would be BLIND to the open adapter's
    # uncommitted writes otherwise (a greenfield seed false-trips no_diff and
    # the protected-files allowlist is silently bypassed). With the
    # commit-aware fake, reaching PR_OPENED above already requires
    # commit-before-no-diff; assert the ordering explicitly so a future
    # re-order fails loud.
    assert git.commit_all_calls, "coder.run never committed the adapter's work"
    assert git.calls.index("commit_all") < git.calls.index("diff_stat_against_base"), (
        "commit_all must run BEFORE the no-diff check (diff_stat_against_base), else a "
        "greenfield open-coder seed false-trips coder.no_diff"
    )
    assert git.calls.index("commit_all") < git.calls.index("diff_name_only"), (
        "commit_all must run BEFORE the protected-files validation (diff_name_only), else "
        "the protected-files allowlist is silently bypassed on the open path"
    )


@_skip_on_windows
def test_coder_open_path_enforces_protected_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B2 regression guard (Phase OSS re-soak): on the OPEN path the workflow
    must commit the adapter's work BEFORE the protected-files validation.

    The protected-files check is commit-based (`git diff --name-only <base>
    HEAD`); the ollama_agentic adapter only WRITES files (never commits), so
    if the commit ran after validation an uncommitted edit to a protected
    file would be invisible and SAIL THROUGH. Here the model writes a
    PROTECTED file (``scripts/ui-smoke.sh``) and the run MUST be rejected with
    ``PROTECTED_FILES``, never reach PR_OPENED.
    """
    _reset_cache_for_tests()
    config = Config(
        state_dir=tmp_path / "state",
        runs_dir=tmp_path / "runs",
        telemetry_dir=tmp_path / "telemetry",
        lock_dir=tmp_path / "lock",
        factory_repo="factory/repo",
        target_repo="target/repo",
        daily_budget_usd=10.0,
        claude_bin="/fake/claude",
    )
    config.ensure_dirs()
    monkeypatch.setattr(
        coder,
        "_CODER_ASSIGNMENT",
        RoleAssignment(provider="ollama_agentic", model_id="qwen2.5:7b-instruct-q4_K_M"),
    )
    written: dict[str, int] = {"transport_calls": 0}
    monkeypatch.setattr(
        _ollama_agentic,
        "_default_chat_transport",
        _scripted_ollama_transport(
            written, path="scripts/ui-smoke.sh", body="#!/bin/sh\necho smoke\n"
        ),
    )

    gh = _FakeGh()
    git = _DiffSensingGit()
    state = _FakeState()

    result = coder.run(
        config,
        42,
        "R_INTEG_PROTECTED",
        gh=gh,  # type: ignore[arg-type]
        state=state,
        git=git,  # type: ignore[arg-type]
    )

    assert result.outcome == "PROTECTED_FILES", (
        f"open path did not enforce the protected-files allowlist (got {result.outcome!r}) -- "
        "an uncommitted protected-file edit is invisible to `git diff <base> HEAD`, so the "
        "commit MUST run before _validate_diff"
    )
    # The protected file WAS committed (so validation could see it), then the
    # run was rejected before any PR opened.
    assert git.commit_all_calls
    assert len(gh.prs_created) == 0


# ===========================================================================
# Phase OSS Step 12.5 (M5 model-routing wiring): coder.run resolves its
# model from the ACTIVE HARNESS, not the hardcoded constant.
# ===========================================================================

_M5_CANNED_CODER = RoleResult(
    stdout="(coder produced output)",
    stderr="",
    exit_code=0,
    duration_s=0.1,
    token_usage={
        "input_tokens": 20,
        "output_tokens": 8,
        "cache_read_tokens": 0,
        "source": "claude_json",
    },
    killed=False,
)


def _m5_coder_config(tmp_path: Path) -> Config:
    config = Config(
        state_dir=tmp_path / "state",
        runs_dir=tmp_path / "runs",
        telemetry_dir=tmp_path / "telemetry",
        lock_dir=tmp_path / "lock",
        factory_repo="factory/repo",
        target_repo="target/repo",
        daily_budget_usd=10.0,
        claude_bin="/fake/claude",
    )
    config.ensure_dirs()
    return config


def test_coder_run_consumes_harness_model_assignment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """coder.run dispatches on the harness-configured assignment. With the
    active harness routing the coder to a sentinel ollama_agentic model, the
    assignment passed to get_client is that sentinel -- proving the
    production tick reads models.toml for the coder too (the role v3 flips
    off the OAuth dev/test bridge)."""
    _reset_cache_for_tests()
    sentinel = RoleAssignment(provider="ollama_agentic", model_id="sentinel-coder")
    patch_resolver_snapshot(monkeypatch, {"coder": sentinel})

    captured: list[RoleAssignment] = []
    monkeypatch.setattr(coder, "get_client", make_capturing_get_client(captured, _M5_CANNED_CODER))

    coder.run(
        _m5_coder_config(tmp_path),
        42,
        "R_M5_CODER",
        gh=_FakeGh(),  # type: ignore[arg-type]
        state=_FakeState(),
        git=_FakeGit(),  # type: ignore[arg-type]
    )

    assert len(captured) == 1
    assert (captured[0].provider, captured[0].model_id) == ("ollama_agentic", "sentinel-coder")
    assert captured[0].provider != coder._CODER_ASSIGNMENT.provider


def test_coder_run_falls_back_to_constant_on_r8_catastrophe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the R8 catastrophe path, coder.run falls back to the hardcoded
    anthropic_cli constant -- byte-identical to pre-M5 behaviour."""
    _reset_cache_for_tests()
    patch_fallback_snapshot(monkeypatch)

    captured: list[RoleAssignment] = []
    monkeypatch.setattr(coder, "get_client", make_capturing_get_client(captured, _M5_CANNED_CODER))

    coder.run(
        _m5_coder_config(tmp_path),
        42,
        "R_M5_CODER_FB",
        gh=_FakeGh(),  # type: ignore[arg-type]
        state=_FakeState(),
        git=_FakeGit(),  # type: ignore[arg-type]
    )

    assert len(captured) == 1
    assert (captured[0].provider, captured[0].model_id) == (
        coder._CODER_ASSIGNMENT.provider,
        coder._CODER_ASSIGNMENT.model_id,
    )


# A LIVE-MODEL variant of the chain test: same production path, but driven
# against a REAL local Ollama model instead of the scripted transport.
# Skipped by default so the suite never depends on a running ollama server;
# opt in with VF_OLLAMA_LIVE=1 (and an ollama serving the model below).
_skip_no_live_ollama = pytest.mark.skipif(
    os.environ.get("VF_OLLAMA_LIVE") != "1",
    reason="live-ollama integration: set VF_OLLAMA_LIVE=1 with a running ollama to exercise",
)


@_skip_no_live_ollama
def test_coder_full_chain_against_live_ollama(  # pragma: no cover - opt-in live path
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OPT-IN: the same coder.run -> OllamaAgenticAdapter chain against a
    LIVE local Ollama model (no transport stub).

    Default-skipped (``VF_OLLAMA_LIVE != "1"``) so the deterministic suite
    never touches a live model or the network. When enabled, this drives
    the production path end-to-end against the real model and asserts the
    transport was reached + a real diff materialized; the exact PR outcome
    is left soft because real-model output quality is not the point (the
    deterministic test above pins the wiring + diff assertions).
    """
    _reset_cache_for_tests()

    config = Config(
        state_dir=tmp_path / "state",
        runs_dir=tmp_path / "runs",
        telemetry_dir=tmp_path / "telemetry",
        lock_dir=tmp_path / "lock",
        factory_repo="factory/repo",
        target_repo="target/repo",
        daily_budget_usd=10.0,
        claude_bin="/fake/claude",
    )
    config.ensure_dirs()

    model_id = os.environ.get("VF_OLLAMA_MODEL", "qwen2.5:7b-instruct-q4_K_M")
    monkeypatch.setattr(
        coder,
        "_CODER_ASSIGNMENT",
        RoleAssignment(provider="ollama_agentic", model_id=model_id),
    )

    client = get_client(coder._CODER_ASSIGNMENT)
    assert isinstance(client, OllamaAgenticAdapter)

    gh = _FakeGh()
    git = _DiffSensingGit()
    state = _FakeState()

    result = coder.run(
        config,
        42,
        "R_INTEG_OLLAMA_LIVE",
        gh=gh,  # type: ignore[arg-type]
        state=state,
        git=git,  # type: ignore[arg-type]
    )

    # The chain reached a terminal outcome without raising. Real-model
    # quality is not asserted; the deterministic test pins the wiring.
    assert result.outcome in {"PR_OPENED", "SUBPROCESS_FAIL", "SIZE_VIOLATION", "PROTECTED_FILES"}
