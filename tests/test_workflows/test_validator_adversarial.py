"""Phase M Step M4: split-critic (primary + adversarial) dispatch tests.

Covers the adversarial-blocks-merge rule, short-circuit behavior on
non-PASS primary, cost-ledger row tagging, single-critic-mode fallback
(env-var override + DEEPSEEK_API_KEY absence), and the KDD-2 holdout
regression guard at the dispatch seam: both invocations MUST receive
byte-identical prompts (model identity is the ONLY variable).

The validator module's existing test harness uses dependency-injected
``gh`` / ``runner`` / ``git`` / ``subprocess_mod`` plus a module-level
rebinding of ``_anthropic_cli._default_runner``. For dual-critic
testing we additionally patch :func:`void_furnace.models.factory.get_client`
(via the symbol re-exported on the workflow module) so BOTH the primary
and adversarial slots route to a controllable :class:`_FakeClient` --
mirroring the production seam without requiring real DeepSeek calls.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from void_furnace import holdout
from void_furnace.config import Config
from void_furnace.models import RoleAssignment
from void_furnace.run_dir import RunDir
from void_furnace.types import RoleResult
from void_furnace.workflows import validator

# ---------------------------------------------------------------------
# Helpers / stubs (lightweight; mirror the shape used by test_validator)
# ---------------------------------------------------------------------


def _config(tmp_path: Path) -> Config:
    c = Config(
        state_dir=tmp_path / "state",
        runs_dir=tmp_path / "runs",
        telemetry_dir=tmp_path / "telemetry",
        lock_dir=tmp_path / "lock",
        factory_repo="factory/repo",
        target_repo="target/repo",
        daily_budget_usd=10.0,
        claude_bin="/usr/bin/false",
    )
    c.ensure_dirs()
    return c


_GATE_CLAUDE_MD = """\
# CLAUDE.md

## Gate commands

1. `uv sync`
2. `uv run pytest -q`
3. `uv run ruff check .`
4. `uv run ruff format --check .`
5. `uv run mypy src`
6. `bash scripts/ui-smoke.sh`
"""


def _governance_layout() -> dict[str, str]:
    return {
        "MISSION.md": "# Mission\nBuild a calculator.",
        "FACTORY_RULES.md": "# Rules\nHI-1.",
        "CLAUDE.md": _GATE_CLAUDE_MD,
    }


@dataclass
class _FakeGh:
    pr_views: dict[int, dict[str, Any]] = field(default_factory=dict)
    pr_comments_map: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    pr_checks_map: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    pr_diffs: dict[int, str] = field(default_factory=dict)
    issues: dict[int, dict[str, Any]] = field(default_factory=dict)
    comments_posted: list[tuple[str, int, str]] = field(default_factory=list)
    label_ops: list[tuple[str, str, int, str]] = field(default_factory=list)

    @classmethod
    def make(
        cls,
        *,
        pr_number: int = 50,
        head_sha: str = "deadbeefcafebabe1234567890abcdef12345678",
        issue_number: int = 42,
        issue_body: str = "Implement add(a, b) returning a+b.",
        diff: str = "diff --git a/src/calc/add.py b/src/calc/add.py\n",
    ) -> _FakeGh:
        gh = cls()
        gh.pr_views[pr_number] = {
            "number": pr_number,
            "headRefOid": head_sha,
            "headRefName": f"factory/issue-{issue_number}-RUN",
            "body": "## Dark Factory PR\nCloses #" + str(issue_number),
            "closingIssuesReferences": [{"number": issue_number}],
            "labels": [{"name": "factory:needs-review"}],
        }
        gh.pr_comments_map[pr_number] = []
        gh.pr_checks_map[pr_number] = [
            {"name": "ci", "status": "completed", "conclusion": "success"},
        ]
        gh.pr_diffs[pr_number] = diff
        gh.issues[issue_number] = {
            "number": issue_number,
            "title": "add",
            "body": issue_body,
            "labels": [],
            "state": "open",
        }
        return gh

    def get_pr_view(self, repo: str, pr_number: int) -> dict[str, Any]:
        return dict(self.pr_views[pr_number])

    def get_pr_comments(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        return list(self.pr_comments_map.get(pr_number, []))

    def get_pr_checks(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        return list(self.pr_checks_map.get(pr_number, []))

    def get_pr_diff(self, repo: str, pr_number: int) -> str:
        return self.pr_diffs.get(pr_number, "")

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        return dict(self.issues[number])

    def add_label(self, repo: str, issue_number: int, label: str) -> None:
        self.label_ops.append(("add", repo, issue_number, label))

    def remove_label(self, repo: str, issue_number: int, label: str) -> None:
        self.label_ops.append(("remove", repo, issue_number, label))

    def comment(self, repo: str, issue_number: int, body: str) -> None:
        self.comments_posted.append((repo, issue_number, body))
        self.pr_comments_map.setdefault(issue_number, []).append({"body": body})


@dataclass
class _FakeGit:
    clone_layout: dict[str, str] = field(default_factory=_governance_layout)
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
        dest.mkdir(parents=True, exist_ok=True)
        for rel, content in self.clone_layout.items():
            t = dest / rel
            t.parent.mkdir(parents=True, exist_ok=True)
            t.write_text(content, encoding="utf-8")

    def tree_files(self, clone: Path, *, timeout_s: int = 30) -> list[str]:
        return []

    def merge_base(self, clone: Path, ref_a: str, ref_b: str, *, timeout_s: int = 30) -> str:
        return "fakebase"

    def diff_name_only(self, clone: Path, base_sha: str, *, timeout_s: int = 30) -> list[str]:
        return []


@dataclass
class _FakeCompleted:
    returncode: int = 0
    stdout: str = ""
    stderr: str = ""


@dataclass
class _FakeSubprocess:
    calls: list[list[str]] = field(default_factory=list)
    # Optional gate overrides: longest matching key (substring of the joined
    # argv) wins. Default empty -> every command returns returncode 0.
    overrides: dict[str, _FakeCompleted] = field(default_factory=dict)

    def run(
        self,
        args: list[str],
        capture_output: bool = False,
        text: bool = False,
        shell: bool = False,
        cwd: str | None = None,
        timeout: int | None = None,
    ) -> _FakeCompleted:
        assert shell is False
        self.calls.append(list(args))
        joined = " ".join(args)
        best: tuple[str, _FakeCompleted] | None = None
        for key, comp in self.overrides.items():
            if key in joined and (best is None or len(key) > len(best[0])):
                best = (key, comp)
        if best is not None:
            return best[1]
        return _FakeCompleted(returncode=0, stdout="", stderr="")


class _FakeCostLedger:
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


class _FakeClient:
    """Replay-by-role ModelClient stub.

    Configured with a ``role_to_result`` mapping that returns the
    canned :class:`RoleResult` per ``role`` name. Every ``invoke()``
    is recorded for assertion (role + prompt + assignment).
    """

    def __init__(self, *, role_to_result: dict[str, RoleResult]) -> None:
        self.provider = "fake"
        self.role_to_result = role_to_result
        self.calls: list[dict[str, Any]] = []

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
        self.calls.append(
            {
                "role": role,
                "prompt": prompt,
                "assignment": assignment,
                "cwd": cwd,
                "timeout_s": timeout_s,
            }
        )
        if role not in self.role_to_result:
            raise KeyError(f"unexpected role: {role!r}")
        return self.role_to_result[role]


def _make_role_result(
    *,
    verdict: str = "PASS",
    reason: str = "ok",
    exit_code: int = 0,
    killed: bool = False,
    input_tokens: int = 100,
    output_tokens: int = 20,
) -> RoleResult:
    return RoleResult(
        stdout=f"VERDICT: {verdict}\nREASON: {reason}\n",
        stderr="",
        exit_code=exit_code,
        duration_s=0.1,
        token_usage={
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_read_tokens": 0,
            "source": "claude_json",
        },
        killed=killed,
    )


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    return _config(tmp_path)


@pytest.fixture(autouse=True)
def _enable_dual_critic(monkeypatch: pytest.MonkeyPatch) -> None:
    """Dual-critic mode is the v1 default per D10, but the runtime
    guard in ``_should_run_adversarial`` also requires DEEPSEEK_API_KEY
    to be set (paired-safety: avoid crashing the tick on missing
    credentials). Set a dummy value here so every test in this file
    exercises the dual-critic path by default; tests that want to
    disable it monkeypatch the env var explicitly.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", "dummy-test-key-not-used")
    monkeypatch.delenv("VF_OVERRIDE_VALIDATOR_MODE", raising=False)


def _install_fake_client(
    monkeypatch: pytest.MonkeyPatch,
    fake: _FakeClient,
) -> None:
    """Route every ``get_client(...)`` call inside the validator module
    to the same shared :class:`_FakeClient`. Both ``validator_primary``
    and ``validator_adversarial`` invocations land on the same recorder
    so the test can assert byte-identical prompts at the dispatch seam.
    """
    monkeypatch.setattr(validator, "get_client", lambda assignment: fake)


def _route_open_adversarial(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the adversarial slot resolve to an OPEN (llamacpp) provider.

    The default v1 resolve pins the adversarial to deepseek (non-open); the T6
    suppression only applies to open providers, so these tests must override the
    resolved assignment. Primary stays anthropic_cli (Claude-class).
    """
    primary = RoleAssignment(provider="anthropic_cli", model_id="claude-sonnet-4-6", params={})
    adversarial = RoleAssignment(provider="llamacpp_agentic", model_id="coder-30b", params={})
    monkeypatch.setattr(
        validator.harness, "resolve_validator_slots", lambda _p, _a: (primary, adversarial)
    )


# ---------------------------------------------------------------------
# Both-pass / adversarial-blocks / short-circuit semantics
# ---------------------------------------------------------------------


def test_both_critics_pass_merge_eligible(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    """Primary PASS + adversarial PASS -> merge eligible (factory:approved)."""
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="PASS"),
            "validator_adversarial": _make_role_result(verdict="PASS"),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess()
    cost = _FakeCostLedger()

    result = validator.run(
        cfg,
        50,
        "RDUAL_BOTH_PASS",
        gh=gh,
        git=git,
        subprocess_mod=sp,
        cost_ledger=cost,
    )

    assert result.outcome == "VERDICT_POSTED"
    assert result.verdict is not None
    assert result.verdict.outcome == "PASS"
    # Both critics were called exactly once.
    role_calls = [c["role"] for c in fake.calls]
    assert role_calls == ["validator_primary", "validator_adversarial"]
    # Approved label transitions.
    label_pairs = [(op, label) for (op, _r, _n, label) in gh.label_ops]
    assert ("add", "factory:approved") in label_pairs
    assert ("remove", "factory:needs-review") in label_pairs


def test_primary_pass_adversarial_needs_fix_blocked(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adversarial NEEDS_FIX over primary PASS -> merge blocked, adversarial wins.

    Also the T6 non-open guard: the default-resolved adversarial is deepseek (not
    an OPEN provider), so the gates+primary-win suppression does NOT apply and the
    veto stands. If T6 ever over-reached to suppress non-open adversarials, this
    test would flip to PASS and fail.
    """
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="PASS"),
            "validator_adversarial": _make_role_result(
                verdict="NEEDS_FIX", reason="adversarial flagged regression"
            ),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess()
    cost = _FakeCostLedger()

    result = validator.run(
        cfg, 50, "RDUAL_ADV_BLOCK", gh=gh, git=git, subprocess_mod=sp, cost_ledger=cost
    )

    assert result.outcome == "VERDICT_POSTED"
    assert result.verdict is not None
    assert result.verdict.outcome == "NEEDS_FIX"
    # Adversarial's reason surfaces in the posted comment.
    assert "adversarial flagged regression" in gh.comments_posted[0][2]
    # Both critics were invoked.
    assert [c["role"] for c in fake.calls] == [
        "validator_primary",
        "validator_adversarial",
    ]
    label_pairs = [(op, label) for (op, _r, _n, label) in gh.label_ops]
    assert ("add", "factory:needs-fix") in label_pairs
    assert ("remove", "factory:needs-review") in label_pairs


def test_primary_pass_adversarial_reject_blocked(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adversarial REJECT over primary PASS -> merge blocked.

    Reject-invariant (settled 2026-07-02): the adversarial REJECT that
    overrides primary's PASS is downgraded to NEEDS_FIX before labels, so the
    merge is blocked via `factory:needs-fix` (the PR gets fix-pr retries and
    escalates to needs-human after the coder fix-budget cap) -- NEVER terminal
    `factory:rejected`. This proves the invariant covers the adversarial
    critic path, not just the primary.
    """
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="PASS"),
            "validator_adversarial": _make_role_result(
                verdict="REJECT", reason="adversarial says design is unsound"
            ),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess()
    cost = _FakeCostLedger()

    result = validator.run(
        cfg, 50, "RDUAL_ADV_REJ", gh=gh, git=git, subprocess_mod=sp, cost_ledger=cost
    )

    assert result.outcome == "VERDICT_POSTED"
    assert result.verdict is not None
    assert result.verdict.outcome == "NEEDS_FIX"
    # The adversarial rationale is preserved in the downgraded reason (comment).
    assert "adversarial says design is unsound" in gh.comments_posted[0][2]
    label_pairs = [(op, label) for (op, _r, _n, label) in gh.label_ops]
    assert ("add", "factory:needs-fix") in label_pairs
    assert ("add", "factory:rejected") not in label_pairs


# ---------------------------------------------------------------------
# T6 (OSS-F flip): open-model adversarial critic -- gates+primary win
# ---------------------------------------------------------------------


def test_open_adversarial_false_reject_downgraded_to_advisory(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T6: a lone OPEN-provider adversarial NEEDS_FIX does NOT override primary
    PASS when all gates pass (the PR #154 case). Verdict is PASS, and the
    suppressed verdict is surfaced as an advisory note (observable, not silent)."""
    _route_open_adversarial(monkeypatch)
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="PASS"),
            "validator_adversarial": _make_role_result(
                verdict="NEEDS_FIX", reason="divide(nan,0) raises wrong error (hallucinated)"
            ),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess()  # all 6 gates exit 0
    cost = _FakeCostLedger()

    result = validator.run(
        cfg, 50, "RT6_ADVISORY", gh=gh, git=git, subprocess_mod=sp, cost_ledger=cost
    )

    assert result.outcome == "VERDICT_POSTED"
    assert result.verdict is not None
    assert result.verdict.outcome == "PASS"  # open adversarial suppressed
    label_pairs = [(op, label) for (op, _r, _n, label) in gh.label_ops]
    assert ("add", "factory:approved") in label_pairs
    # The suppressed adversarial verdict is surfaced (observable, not silent).
    body = gh.comments_posted[0][2]
    assert "advisory" in body.lower()
    assert "NEEDS_FIX" in body


def test_open_adversarial_blocks_when_a_gate_fails(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T6 guard: even an OPEN adversarial NEEDS_FIX still blocks when a mechanical
    gate failed -- a real gate failure is never advisory."""
    _route_open_adversarial(monkeypatch)
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="PASS"),
            "validator_adversarial": _make_role_result(verdict="NEEDS_FIX", reason="pytest is red"),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess(
        overrides={"uv run pytest": _FakeCompleted(returncode=1, stdout="FAILED", stderr="")}
    )
    cost = _FakeCostLedger()

    result = validator.run(
        cfg, 50, "RT6_GATEFAIL", gh=gh, git=git, subprocess_mod=sp, cost_ledger=cost
    )

    assert result.verdict is not None
    assert result.verdict.outcome == "NEEDS_FIX"  # gate failed -> override not suppressed


# ---------------------------------------------------------------------
# Spike Step 1: deterministic gate-red guard (over-pass hole)
# ---------------------------------------------------------------------


def test_gate_red_overrides_pass_single_critic(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Primary PASS + a red gate + single-critic mode -> NEEDS_FIX.

    Isolates the deterministic guard: no adversarial runs, the LLM
    returned PASS, but mypy exited non-zero -> the gate-red guard forces
    NEEDS_FIX. This is the over-pass hole the spike closes -- a weaker
    primary critic that PASSes a gate-RED diff is no longer trusted.
    """
    monkeypatch.setenv("VF_OVERRIDE_VALIDATOR_MODE", "single")
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="PASS"),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess(
        overrides={"uv run mypy src": _FakeCompleted(returncode=1, stdout="error: bad", stderr="")}
    )
    cost = _FakeCostLedger()

    result = validator.run(
        cfg, 50, "RGATE_RED_SINGLE", gh=gh, git=git, subprocess_mod=sp, cost_ledger=cost
    )

    assert result.outcome == "VERDICT_POSTED"
    assert result.verdict is not None
    assert result.verdict.outcome == "NEEDS_FIX"
    assert "gate-red guard" in result.verdict.reason
    assert "mypy" in result.verdict.reason
    # Only the primary critic ran.
    assert [c["role"] for c in fake.calls] == ["validator_primary"]
    label_pairs = [(op, label) for (op, _r, _n, label) in gh.label_ops]
    assert ("add", "factory:needs-fix") in label_pairs
    assert ("remove", "factory:needs-review") in label_pairs


def test_gate_red_overrides_pass_both_critics_pass(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both critics PASS but a gate is red -> NEEDS_FIX.

    The adversarial-blocks rule can't catch this (adversarial also said
    PASS); only the deterministic gate-red guard does.
    """
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="PASS"),
            "validator_adversarial": _make_role_result(verdict="PASS"),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess(
        overrides={"uv run pytest": _FakeCompleted(returncode=1, stdout="1 failed", stderr="")}
    )
    cost = _FakeCostLedger()

    result = validator.run(
        cfg, 50, "RGATE_RED_DUAL", gh=gh, git=git, subprocess_mod=sp, cost_ledger=cost
    )

    assert result.verdict is not None
    assert result.verdict.outcome == "NEEDS_FIX"
    assert "pytest" in result.verdict.reason


def test_gate_green_pass_stays_pass(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    """All gates green + both critics PASS -> PASS unchanged (guard no-op)."""
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="PASS"),
            "validator_adversarial": _make_role_result(verdict="PASS"),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess()  # all gates exit 0
    cost = _FakeCostLedger()

    result = validator.run(
        cfg, 50, "RGATE_GREEN", gh=gh, git=git, subprocess_mod=sp, cost_ledger=cost
    )

    assert result.verdict is not None
    assert result.verdict.outcome == "PASS"


def test_gate_red_override_pure_function() -> None:
    """``_gate_red_override`` pure-function contract.

    - PASS + red gate -> NEEDS_FIX, failing command named in the reason.
    - PASS + all green -> unchanged.
    - non-PASS -> unchanged regardless of gate state (only ever more
      conservative).
    """
    green = [validator.GateOutput("uv run pytest -q", "", "", 0)]
    red = [
        validator.GateOutput("uv run pytest -q", "", "", 0),
        validator.GateOutput("uv run mypy src", "err", "", 1),
    ]
    passing = validator.Verdict(
        outcome="PASS", reason="looks good", raw_output="raw", role="validator", run_id="R"
    )
    out = validator._gate_red_override(passing, red, "R")
    assert out.outcome == "NEEDS_FIX"
    assert "mypy" in out.reason
    out2 = validator._gate_red_override(passing, green, "R")
    assert out2.outcome == "PASS"
    assert out2.reason == "looks good"
    nfx = validator.Verdict(
        outcome="NEEDS_FIX", reason="x", raw_output="", role="validator", run_id="R"
    )
    assert validator._gate_red_override(nfx, red, "R").outcome == "NEEDS_FIX"


def test_refute_says_bogus_parser() -> None:
    """C parser: only a clear BOGUS drops the veto; REAL / junk / empty keep it."""
    assert validator._refute_says_bogus("REFUTE_VERDICT: BOGUS\nREASON: x")
    assert validator._refute_says_bogus("refute_verdict:  bogus  ")  # case-insensitive
    assert not validator._refute_says_bogus("REFUTE_VERDICT: REAL")
    assert not validator._refute_says_bogus("no verdict here")
    assert not validator._refute_says_bogus("")


def _refute_result(verdict: str) -> RoleResult:
    return RoleResult(
        stdout=f"REFUTE_VERDICT: {verdict}\nREASON: traced control flow.\n",
        stderr="",
        exit_code=0,
        duration_s=0.1,
        token_usage={
            "input_tokens": 50,
            "output_tokens": 10,
            "cache_read_tokens": 0,
            "source": "claude_json",
        },
        killed=False,
    )


def test_c_refute_pass_bogus_downgrades_end_to_end(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Integration: a single OPEN critic false-rejects with a LOGIC-bug claim
    that names NO test (so A' does not fire) -> the C refute pass returns BOGUS
    -> downgraded to PASS -> factory:approved. Both passes ran on coder-30b.
    """
    primary = RoleAssignment(provider="llamacpp", model_id="coder-30b", params={})
    monkeypatch.setattr(
        validator.harness, "resolve_validator_slots", lambda _p, _a: (primary, None)
    )
    logic_bug = (
        "The divide function checks for zero before validating that the operands "
        "are finite, which violates the required ordering of checks."
    )
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="NEEDS_FIX", reason=logic_bug),
            "validator_refute": _refute_result("BOGUS"),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess()  # gates green
    cost = _FakeCostLedger()

    result = validator.run(cfg, 50, "RC_BOGUS", gh=gh, git=git, subprocess_mod=sp, cost_ledger=cost)

    assert result.verdict is not None
    assert result.verdict.outcome == "PASS"
    assert "refute pass" in result.verdict.reason
    label_pairs = [(op, label) for (op, _r, _n, label) in gh.label_ops]
    assert ("add", "factory:approved") in label_pairs
    assert [c["role"] for c in fake.calls] == ["validator_primary", "validator_refute"]


def test_c_refute_pass_real_keeps_veto_end_to_end(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Integration: the refute pass returns REAL -> the non-PASS stands
    (factory:needs-fix). The veto is only dropped on a confident BOGUS.
    """
    primary = RoleAssignment(provider="llamacpp", model_id="coder-30b", params={})
    monkeypatch.setattr(
        validator.harness, "resolve_validator_slots", lambda _p, _a: (primary, None)
    )
    logic_bug = "The subtract function loses precision by converting to float mid-computation."
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="NEEDS_FIX", reason=logic_bug),
            "validator_refute": _refute_result("REAL"),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess()  # gates green
    cost = _FakeCostLedger()

    result = validator.run(cfg, 50, "RC_REAL", gh=gh, git=git, subprocess_mod=sp, cost_ledger=cost)

    assert result.verdict is not None
    assert result.verdict.outcome == "NEEDS_FIX"
    label_pairs = [(op, label) for (op, _r, _n, label) in gh.label_ops]
    assert ("add", "factory:needs-fix") in label_pairs
    assert [c["role"] for c in fake.calls] == ["validator_primary", "validator_refute"]


def test_open_critic_reject_on_red_gates_downgraded_no_refute(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject-invariant + the PR #181 evidence case, exactly.

    A lone OPEN critic (coder-30b) REJECTs a BUILT PR whose gates are RED
    (`void_furnace_calc` PR #181: `ModuleNotFoundError: No module named 'src'`
    -- a fixable src-layout issue coder-30b mis-called unfixable). The C refute
    pass does NOT fire on red gates (it only fact-checks gate-GREEN non-PASS
    verdicts), so the REJECT survives to the reject-invariant downgrade ->
    NEEDS_FIX -> `factory:needs-fix` (a fix-pr retry; the recovery sweep
    escalates to needs-human after the coder fix-budget cap). NEVER terminal
    `factory:rejected`.
    """
    primary = RoleAssignment(provider="llamacpp", model_id="coder-30b", params={})
    monkeypatch.setattr(
        validator.harness, "resolve_validator_slots", lambda _p, _a: (primary, None)
    )
    module_not_found = (
        "ModuleNotFoundError: No module named 'src'. The package layout cannot be "
        "resolved and this cannot be fixed with a simple follow-up."
    )
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="REJECT", reason=module_not_found),
            # A refute result is configured but MUST NOT be consumed (gates red).
            "validator_refute": _refute_result("BOGUS"),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess(
        overrides={
            "uv run pytest": _FakeCompleted(
                returncode=1, stdout="ModuleNotFoundError: No module named 'src'", stderr=""
            )
        }
    )
    cost = _FakeCostLedger()

    result = validator.run(cfg, 50, "RC_181", gh=gh, git=git, subprocess_mod=sp, cost_ledger=cost)

    assert result.verdict is not None
    assert result.verdict.outcome == "NEEDS_FIX"
    # Model rejection rationale preserved for the coder's fix-pr attempt.
    assert "ModuleNotFoundError" in result.verdict.reason
    # Refute did NOT fire (red gates): only the primary critic ran.
    assert [c["role"] for c in fake.calls] == ["validator_primary"]
    label_pairs = [(op, label) for (op, _r, _n, label) in gh.label_ops]
    assert ("add", "factory:needs-fix") in label_pairs
    assert ("add", "factory:rejected") not in label_pairs
    assert ("remove", "factory:needs-review") in label_pairs


def test_c_refute_named_test_claim_bogus_downgrades_end_to_end(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The #171/#175 shape (reason NAMES a test it claims fails) now flows through
    C's fact-check -- NOT a deterministic regex (A' was removed after the PR #240
    audit). Refute BOGUS -> PASS -> factory:approved.
    """
    primary = RoleAssignment(provider="llamacpp", model_id="coder-30b", params={})
    monkeypatch.setattr(
        validator.harness, "resolve_validator_slots", lambda _p, _a: (primary, None)
    )
    r175 = (
        "The divide function raises 'divide by zero' instead of 'not finite', "
        "failing the test case test_divide_by_zero_nan_ordering()."
    )
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="NEEDS_FIX", reason=r175),
            "validator_refute": _refute_result("BOGUS"),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess()  # gates green
    cost = _FakeCostLedger()

    result = validator.run(cfg, 50, "RC_175", gh=gh, git=git, subprocess_mod=sp, cost_ledger=cost)

    assert result.verdict is not None
    assert result.verdict.outcome == "PASS"
    # The named-test claim was fact-checked (refute ran), not regex-downgraded.
    assert [c["role"] for c in fake.calls] == ["validator_primary", "validator_refute"]
    label_pairs = [(op, label) for (op, _r, _n, label) in gh.label_ops]
    assert ("add", "factory:approved") in label_pairs


def test_c_refute_governance_collision_keeps_veto_end_to_end(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression for the PR #240 audit hole. A genuine governance/design REJECT
    whose reason happens to NAME a passing test AND use a failure verb -- the exact
    string the removed A' regex would have auto-merged -- now goes through C's
    fact-check. Refute REAL -> the veto STANDS (never factory:approved).
    """
    primary = RoleAssignment(provider="llamacpp", model_id="coder-30b", params={})
    monkeypatch.setattr(
        validator.harness, "resolve_validator_slots", lambda _p, _a: (primary, None)
    )
    governance = (
        "Violates MISSION.md: the calculator now performs network I/O and returns "
        "the wrong value offline. test_add passes but does not cover this path."
    )
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="REJECT", reason=governance),
            "validator_refute": _refute_result("REAL"),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess()  # gates green -- the hole was that green gates 'disproved' this
    cost = _FakeCostLedger()

    result = validator.run(cfg, 50, "RC_GOV", gh=gh, git=git, subprocess_mod=sp, cost_ledger=cost)

    assert result.verdict is not None
    # NOT auto-merged: the fact-check kept the veto despite the test-name+failure-verb.
    assert result.verdict.outcome != "PASS"
    label_pairs = [(op, label) for (op, _r, _n, label) in gh.label_ops]
    assert ("add", "factory:approved") not in label_pairs
    assert "validator_refute" in [c["role"] for c in fake.calls]


# ---------------------------------------------------------------------
# Phase CV Step 3: verdict-vs-gate contradiction detector + red-gate re-guard
# ---------------------------------------------------------------------


def test_reason_contradicts_green_gate_pure_function() -> None:
    """``_reason_contradicts_green_gate`` fires ONLY on a claimed test failure
    against a GREEN pytest gate; never on coverage-gap / semantic claims
    (PR #240) and never when no green pytest gate exists.
    """
    green_pytest = [
        validator.GateOutput("uv run pytest -q", "85 passed", "", 0),
        validator.GateOutput("uv run ruff check .", "UP007", "", 1),
    ]
    red_pytest = [validator.GateOutput("uv run pytest -q", "1 failed", "", 1)]
    no_pytest = [validator.GateOutput("uv run mypy src", "", "", 0)]

    contradicts = validator._reason_contradicts_green_gate
    # Fires: a claimed EXISTING-test failure while pytest is green.
    assert contradicts("There is a failing test in the suite.", green_pytest) is True
    assert contradicts("The tests are failing after this change.", green_pytest) is True
    assert contradicts("test_add fails; assertion failed on the sum.", green_pytest) is True
    assert contradicts("A test failure blocks the merge.", green_pytest) is True
    assert contradicts("pytest failed on the rounding path.", green_pytest) is True
    # Does NOT fire: coverage-gap / semantic claims a green gate cannot disprove.
    assert contradicts("No test covers the divide-by-zero branch.", green_pytest) is False
    assert contradicts("The diff is missing a test for the nan path.", green_pytest) is False
    assert contradicts("This adds a new test for add().", green_pytest) is False
    assert contradicts("Violates MISSION.md: performs network I/O offline.", green_pytest) is False
    # Does NOT fire: the six negated / coverage-gap phrasings a green pytest gate
    # cannot disprove (PR #240 danger zone -- no existing test RAN and FAILED).
    assert contradicts("no failing tests were added for the new path", green_pytest) is False
    assert contradicts("no failing tests exist for X", green_pytest) is False
    assert contradicts("tests fail to cover the edge case", green_pytest) is False
    assert contradicts("existing tests fail to exercise the nan path", green_pytest) is False
    assert contradicts("the PR lacks failing tests demonstrating the bug", green_pytest) is False
    assert contradicts("no test fails currently for the untested branch", green_pytest) is False
    # Does NOT fire: no GREEN pytest gate to contradict.
    assert contradicts("The tests are failing.", red_pytest) is False
    assert contradicts("The tests are failing.", no_pytest) is False
    # Empty reason -> False.
    assert contradicts("", green_pytest) is False


def test_c_refute_fires_on_contradiction_with_unrelated_red_gate(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Soak round 1 / PR #199, exactly. A lone OPEN critic HALLUCINATES a test
    failure (pytest is 85/85 GREEN) while an UNRELATED gate (ruff) is RED. The
    widened precondition (``_reason_contradicts_green_gate``) fires the refute
    pass -- previously SKIPPED because not every gate was green -- and refute
    returns BOGUS. The verdict drops to PASS, then the RE-APPLIED gate-red
    override re-forces NEEDS_FIX with the REAL ruff reason (never the hallucinated
    test-failure, never a bad merge on the still-red PR).
    """
    primary = RoleAssignment(provider="llamacpp", model_id="coder-30b", params={})
    monkeypatch.setattr(
        validator.harness, "resolve_validator_slots", lambda _p, _a: (primary, None)
    )
    hallucination = (
        "The pytest suite has a failing test: test_add_precision raises an "
        "AssertionError on the rounding case, so the PR is not mergeable."
    )
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="NEEDS_FIX", reason=hallucination),
            "validator_refute": _refute_result("BOGUS"),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    # pytest GREEN (85/85); ruff check RED (an unrelated UP007 finding).
    sp = _FakeSubprocess(
        overrides={
            "ruff check": _FakeCompleted(
                returncode=1, stdout="src/calc/add.py:1:1: UP007 Use X | Y", stderr=""
            )
        }
    )
    cost = _FakeCostLedger()

    result = validator.run(cfg, 50, "RC_199", gh=gh, git=git, subprocess_mod=sp, cost_ledger=cost)

    assert result.verdict is not None
    # Refute WAS invoked (previously skipped: not all gates green).
    assert [c["role"] for c in fake.calls] == ["validator_primary", "validator_refute"]
    # End state: NEEDS_FIX with the REAL red-gate reason -- NOT the hallucination.
    assert result.verdict.outcome == "NEEDS_FIX"
    assert "ruff check" in result.verdict.reason
    assert "test_add_precision" not in result.verdict.reason
    # No bad merge: never factory:approved on a still-red PR.
    label_pairs = [(op, label) for (op, _r, _n, label) in gh.label_ops]
    assert ("add", "factory:needs-fix") in label_pairs
    assert ("add", "factory:approved") not in label_pairs
    # The coder's fix prompt receives the deterministic ruff evidence (Step 2).
    body = gh.comments_posted[-1][2]
    assert "UP007" in body


def test_genuine_red_gate_no_contradiction_skips_refute(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control case for the widened precondition: a genuine red-gate NEEDS_FIX
    whose reason does NOT contradict any green gate leaves today's behavior
    UNTOUCHED. The mypy gate is RED and the critic's reason is about that type
    error (no test-failure claim), so ``_reason_contradicts_green_gate`` does NOT
    fire and the refute pass is NOT invoked -- the NEEDS_FIX (real reason) stands.
    """
    primary = RoleAssignment(provider="llamacpp", model_id="coder-30b", params={})
    monkeypatch.setattr(
        validator.harness, "resolve_validator_slots", lambda _p, _a: (primary, None)
    )
    type_error = (
        "mypy reports an incompatible return type in add.py: the function is "
        "annotated to return int but returns a float."
    )
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="NEEDS_FIX", reason=type_error),
            # A refute result is configured but MUST NOT be consumed.
            "validator_refute": _refute_result("BOGUS"),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    # pytest GREEN; mypy RED. The reason names mypy, not a test failure.
    sp = _FakeSubprocess(
        overrides={
            "mypy src": _FakeCompleted(
                returncode=1, stdout="add.py:1: error: Incompatible return value", stderr=""
            )
        }
    )
    cost = _FakeCostLedger()

    result = validator.run(cfg, 50, "RC_NC", gh=gh, git=git, subprocess_mod=sp, cost_ledger=cost)

    assert result.verdict is not None
    # Refute NOT invoked (no contradiction, and not all-green).
    assert [c["role"] for c in fake.calls] == ["validator_primary"]
    assert result.verdict.outcome == "NEEDS_FIX"
    assert "mypy" in result.verdict.reason
    label_pairs = [(op, label) for (op, _r, _n, label) in gh.label_ops]
    assert ("add", "factory:needs-fix") in label_pairs


def test_c_refute_real_on_contradiction_keeps_veto(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The contradiction path still lets the MODEL decide (PR #240 lesson). Same
    #199 shape (test-failure claim + green pytest + red ruff) but refute returns
    REAL -> the veto STANDS as NEEDS_FIX; nothing is mechanically downgraded.
    """
    primary = RoleAssignment(provider="llamacpp", model_id="coder-30b", params={})
    monkeypatch.setattr(
        validator.harness, "resolve_validator_slots", lambda _p, _a: (primary, None)
    )
    claim = "The tests are failing -- test_divide returns the wrong value for the nan case."
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="NEEDS_FIX", reason=claim),
            "validator_refute": _refute_result("REAL"),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess(
        overrides={"ruff check": _FakeCompleted(returncode=1, stdout="UP007", stderr="")}
    )
    cost = _FakeCostLedger()

    result = validator.run(cfg, 50, "RC_CR", gh=gh, git=git, subprocess_mod=sp, cost_ledger=cost)

    assert result.verdict is not None
    # Refute DID run (contradiction fired) but returned REAL -> veto stands.
    assert [c["role"] for c in fake.calls] == ["validator_primary", "validator_refute"]
    assert result.verdict.outcome == "NEEDS_FIX"
    label_pairs = [(op, label) for (op, _r, _n, label) in gh.label_ops]
    assert ("add", "factory:approved") not in label_pairs


def test_c_refute_fires_on_contradiction_reject_branch(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The widened precondition explicitly admits REJECT too. Same #199 shape but
    the lone OPEN critic returns REJECT (not NEEDS_FIX): contradiction fires ->
    refute runs -> BOGUS drops to PASS -> re-applied gate-red override re-forces
    NEEDS_FIX (real ruff reason) -> reject-invariant is then a no-op. NEVER
    factory:approved (no bad merge) and NEVER terminal factory:rejected.
    """
    primary = RoleAssignment(provider="llamacpp", model_id="coder-30b", params={})
    monkeypatch.setattr(
        validator.harness, "resolve_validator_slots", lambda _p, _a: (primary, None)
    )
    hallucination = (
        "The pytest suite has a failing test: test_add_precision raises an "
        "AssertionError, so this PR is unmergeable."
    )
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="REJECT", reason=hallucination),
            "validator_refute": _refute_result("BOGUS"),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess(
        overrides={"ruff check": _FakeCompleted(returncode=1, stdout="UP007", stderr="")}
    )
    cost = _FakeCostLedger()

    result = validator.run(cfg, 50, "RC_RJ", gh=gh, git=git, subprocess_mod=sp, cost_ledger=cost)

    assert result.verdict is not None
    # Refute IS invoked on the REJECT branch too.
    assert [c["role"] for c in fake.calls] == ["validator_primary", "validator_refute"]
    # End state: NEEDS_FIX with the REAL red-gate reason, never the hallucination.
    assert result.verdict.outcome == "NEEDS_FIX"
    assert "ruff check" in result.verdict.reason
    assert "test_add_precision" not in result.verdict.reason
    label_pairs = [(op, label) for (op, _r, _n, label) in gh.label_ops]
    assert ("add", "factory:needs-fix") in label_pairs
    assert ("add", "factory:approved") not in label_pairs
    assert ("add", "factory:rejected") not in label_pairs


def test_primary_reject_short_circuits(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    """Primary REJECT -> blocked, NO adversarial call.

    The short-circuit (a non-PASS primary skips the adversarial round-trip) is
    unchanged. The final verdict is NEEDS_FIX, not REJECT: the reject-invariant
    downgrades the primary REJECT downstream (after the short-circuit decision),
    so the PR is blocked via `factory:needs-fix`, never `factory:rejected`.
    """
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="REJECT", reason="primary rejected"),
            # Adversarial result is set but MUST not be invoked.
            "validator_adversarial": _make_role_result(verdict="PASS"),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess()
    cost = _FakeCostLedger()

    result = validator.run(
        cfg, 50, "RDUAL_PRI_REJ", gh=gh, git=git, subprocess_mod=sp, cost_ledger=cost
    )

    assert result.outcome == "VERDICT_POSTED"
    assert result.verdict is not None
    assert result.verdict.outcome == "NEEDS_FIX"
    assert "primary rejected" in result.verdict.reason
    label_pairs = [(op, label) for (op, _r, _n, label) in gh.label_ops]
    assert ("add", "factory:needs-fix") in label_pairs
    assert ("add", "factory:rejected") not in label_pairs
    # Short-circuit: only the primary critic was invoked.
    role_calls = [c["role"] for c in fake.calls]
    assert role_calls == ["validator_primary"]
    # Adversarial wasn't called -- zero adversarial calls.
    assert role_calls.count("validator_adversarial") == 0


def test_primary_needs_fix_short_circuits(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    """Primary NEEDS_FIX -> blocked, primary verdict, no adversarial call."""
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="NEEDS_FIX", reason="primary nfx"),
            "validator_adversarial": _make_role_result(verdict="PASS"),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess()
    cost = _FakeCostLedger()

    result = validator.run(
        cfg, 50, "RDUAL_PRI_NFX", gh=gh, git=git, subprocess_mod=sp, cost_ledger=cost
    )

    assert result.outcome == "VERDICT_POSTED"
    assert result.verdict is not None
    assert result.verdict.outcome == "NEEDS_FIX"
    role_calls = [c["role"] for c in fake.calls]
    assert role_calls == ["validator_primary"]


# ---------------------------------------------------------------------
# Cost ledger row tagging
# ---------------------------------------------------------------------


def test_cost_ledger_captures_both_calls(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    """When both critics run, the cost ledger has 2 rows tagged
    ``validator_primary`` + ``validator_adversarial``."""
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="PASS", input_tokens=110),
            "validator_adversarial": _make_role_result(verdict="PASS", input_tokens=220),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess()
    cost = _FakeCostLedger()

    validator.run(cfg, 50, "RCOST_BOTH", gh=gh, git=git, subprocess_mod=sp, cost_ledger=cost)

    assert len(cost.records) == 2
    roles = [r["role"] for r in cost.records]
    assert "validator_primary" in roles
    assert "validator_adversarial" in roles
    # Per-row provider/model attribution stays correct.
    primary_rec = next(r for r in cost.records if r["role"] == "validator_primary")
    adversarial_rec = next(r for r in cost.records if r["role"] == "validator_adversarial")
    assert primary_rec["provider"] == "anthropic_cli"
    assert primary_rec["model_id"] == "claude-sonnet-4-6"
    assert adversarial_rec["provider"] == "deepseek"
    assert adversarial_rec["model_id"] == "deepseek-chat"


def test_cost_ledger_captures_only_primary_when_short_circuited(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Primary != PASS -> ledger has exactly 1 row tagged validator_primary."""
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="NEEDS_FIX"),
            "validator_adversarial": _make_role_result(verdict="PASS"),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess()
    cost = _FakeCostLedger()

    validator.run(cfg, 50, "RCOST_SC", gh=gh, git=git, subprocess_mod=sp, cost_ledger=cost)

    assert len(cost.records) == 1
    assert cost.records[0]["role"] == "validator_primary"


# ---------------------------------------------------------------------
# Single-critic backward-compat (env var + missing key)
# ---------------------------------------------------------------------


def test_single_critic_mode_skips_adversarial_via_env_override(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``VF_OVERRIDE_VALIDATOR_MODE=single`` disables adversarial cleanly."""
    monkeypatch.setenv("VF_OVERRIDE_VALIDATOR_MODE", "single")
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="PASS"),
            "validator_adversarial": _make_role_result(verdict="REJECT"),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess()
    cost = _FakeCostLedger()

    result = validator.run(
        cfg, 50, "RSINGLE_ENV", gh=gh, git=git, subprocess_mod=sp, cost_ledger=cost
    )

    assert result.outcome == "VERDICT_POSTED"
    assert result.verdict is not None
    # Primary PASS stands alone.
    assert result.verdict.outcome == "PASS"
    # Adversarial slot never invoked.
    assert [c["role"] for c in fake.calls] == ["validator_primary"]
    # Cost ledger only has the primary row.
    assert len(cost.records) == 1
    assert cost.records[0]["role"] == "validator_primary"


def test_single_critic_mode_skips_adversarial_when_deepseek_key_missing(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without ``DEEPSEEK_API_KEY`` the dual-critic guard falls back to
    single-critic mode (paired-safety: don't crash the tick).
    """
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="PASS"),
            "validator_adversarial": _make_role_result(verdict="REJECT"),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess()
    cost = _FakeCostLedger()

    result = validator.run(
        cfg, 50, "RSINGLE_NO_KEY", gh=gh, git=git, subprocess_mod=sp, cost_ledger=cost
    )

    assert result.outcome == "VERDICT_POSTED"
    assert result.verdict is not None
    assert result.verdict.outcome == "PASS"
    assert [c["role"] for c in fake.calls] == ["validator_primary"]


# ---------------------------------------------------------------------
# KDD-2 dispatch-seam byte-identity guard (LOAD-BEARING)
# ---------------------------------------------------------------------


def test_both_critics_receive_byte_identical_prompts(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LOAD-BEARING KDD-2 regression guard.

    The whole point of split-critic dispatch is that model identity is
    the ONLY variable changing between primary and adversarial. The
    prompt MUST be byte-identical (no per-slot prefix / suffix, no
    "you are the adversarial critic" injection, no extra context).

    Captures the prompt arg passed to each invoke() and asserts string
    equality. Also asserts the prompt was actually constructed by
    holdout.build_critic_prompt (the holdout-clean path) by re-deriving
    it from the same six inputs and asserting byte equality.
    """
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="PASS"),
            "validator_adversarial": _make_role_result(verdict="PASS"),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess()

    validator.run(cfg, 50, "RBYTE_ID", gh=gh, git=git, subprocess_mod=sp)

    # Two calls: one primary, one adversarial.
    assert len(fake.calls) == 2
    primary_prompt = fake.calls[0]["prompt"]
    adversarial_prompt = fake.calls[1]["prompt"]

    # Load-bearing assertion: byte-identical prompts.
    assert primary_prompt == adversarial_prompt

    # Sanity-check: the prompt was constructed via holdout.build_critic_prompt
    # (not a hand-rolled string that happens to match).
    issue_body = gh.issues[42]["body"]
    diff = gh.pr_diffs[50]
    expected = holdout.build_critic_prompt(
        issue_body=issue_body,
        diff=diff,
        # _FakeSubprocess returns empty stdout/stderr + returncode=0 for
        # every gate; the validator's _combine() wraps that into
        # ``\n[exit_code=0]\n``.
        pytest_output="\n[exit_code=0]\n",
        ui_smoke_output="\n[exit_code=0]\n",
        ci_status="ci: status=completed conclusion=success",
        gates=[
            "uv sync",
            "uv run pytest -q",
            "uv run ruff check .",
            "uv run ruff format --check .",
            "uv run mypy src",
            "bash scripts/ui-smoke.sh",
        ],
    )
    assert primary_prompt == expected


def test_primary_subprocess_fail_skips_adversarial(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Primary subprocess crash (exit!=0) -> SUBPROCESS_FAIL path, no
    adversarial invoke. Cost ledger has the one primary row.
    """
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="PASS", exit_code=1),  # exit_code != 0
            "validator_adversarial": _make_role_result(verdict="PASS"),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess()
    cost = _FakeCostLedger()

    result = validator.run(
        cfg,
        50,
        "RPRIMARY_SUB_FAIL",
        gh=gh,
        git=git,
        subprocess_mod=sp,
        cost_ledger=cost,
    )

    assert result.outcome == "SUBPROCESS_FAIL"
    assert [c["role"] for c in fake.calls] == ["validator_primary"]
    assert len(cost.records) == 1
    assert cost.records[0]["role"] == "validator_primary"


def test_adversarial_subprocess_fail_falls_back_to_primary_pass(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adversarial subprocess crash (infra flake) -> primary PASS stands.

    Rationale: a transient DeepSeek API outage shouldn't block a PR
    that primary approved. Cost ledger still records both attempts.
    """
    fake = _FakeClient(
        role_to_result={
            "validator_primary": _make_role_result(verdict="PASS"),
            "validator_adversarial": _make_role_result(verdict="PASS", exit_code=1),
        }
    )
    _install_fake_client(monkeypatch, fake)
    gh = _FakeGh.make()
    git = _FakeGit()
    sp = _FakeSubprocess()
    cost = _FakeCostLedger()

    result = validator.run(
        cfg, 50, "RADV_FAIL", gh=gh, git=git, subprocess_mod=sp, cost_ledger=cost
    )

    assert result.outcome == "VERDICT_POSTED"
    assert result.verdict is not None
    assert result.verdict.outcome == "PASS"
    # Both invocations happened; both recorded.
    assert [c["role"] for c in fake.calls] == [
        "validator_primary",
        "validator_adversarial",
    ]
    assert len(cost.records) == 2
