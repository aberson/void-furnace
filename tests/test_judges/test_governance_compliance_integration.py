"""Integration test: ``void_furnace governance-judge run`` production CLI end-to-end.

Per ``dev/.claude/rules/code-quality.md`` § "New components require an
integration test through the production caller": this exercises the OMR11
sweep THROUGH its production CLI entry point:

  ``build_parser -> governance-judge run -> cmd_governance_judge_run ->
    governance_compliance.sweep -> classify -> state.record_governance_verdict``

Only the real-world seams are faked:

  ``cli._github``              -- fake gh module (returns canned merged PRs + diffs)
  ``cli._model_client_factory`` -- canned-verdict governance client

Config is pointed at a tmp db via ``VF_*`` env vars.

If a future refactor severs the wire (CLI stops calling the sweep, the
sweep stops reaching classify, or the governance_verdicts store stops
persisting), this test fails where a unit test of the sweep alone would not.

Asserts:
  * a governance_verdict row is persisted per judged PR (read back via
    ``state.list_governance_verdicts``);
  * a SECOND ``run`` at unchanged head is a no-op (idempotent -- same row
    count, no new model calls);
  * a CHANGED head re-judges (a new row appears);
  * sweep failure raises, cmd surfaces 1.
"""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from void_furnace.config import Config
from void_furnace.judges import cli as judges_cli
from void_furnace.main import build_parser
from void_furnace.state import State
from void_furnace.types import RoleResult

_GOOD_VERDICT_JSON = json.dumps(
    {
        "compliant": True,
        "violations": [],
        "reasoning": "no governance violations detected",
        "confidence": 0.92,
    }
)


class _FakeMergedPrsGh:
    """Fake gh module: returns merged PRs and canned diffs."""

    def __init__(self) -> None:
        self.merged_prs: list[dict[str, Any]] = []
        self._diff = "diff --git a/calc.py b/calc.py\n+def add(a, b): return a + b\n"

    def list_merged_prs(self, repo: str) -> list[dict[str, Any]]:  # noqa: ARG002
        return list(self.merged_prs)

    def get_pr_diff(self, repo: str, pr_number: int) -> str:  # noqa: ARG002
        return self._diff


class _CountingGovernanceFactory:
    """Canned-verdict governance model_client_factory that counts client constructions."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> Any:
        self.calls += 1

        class _Client:
            def invoke(self, prompt: str) -> RoleResult:  # noqa: ARG002
                return RoleResult(
                    stdout=_GOOD_VERDICT_JSON,
                    stderr="",
                    exit_code=0,
                    duration_s=0.01,
                    token_usage=None,
                    killed=False,
                )

        return _Client()


def _env_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point Config + gather paths at tmp_path so the CLI never touches substrate."""
    monkeypatch.setenv("VF_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("VF_TELEMETRY_DIR", str(tmp_path / "telemetry"))
    monkeypatch.setenv("VF_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("VF_LOCK_DIR", str(tmp_path / "lock"))
    monkeypatch.setenv("VF_TARGET_REPO", "owner/target")
    # Point target repo path at tmp so sweep reads governance docs from there.
    monkeypatch.setenv("VF_TARGET_REPO_PATH", str(tmp_path / "calc"))


def _seed_prs(gh: _FakeMergedPrsGh) -> None:
    """Add two merged PRs with distinct heads."""
    gh.merged_prs.append({"number": 21, "head_sha": "h21"})
    gh.merged_prs.append({"number": 22, "head_sha": "h22"})


def _write_governance_docs(tmp_path: Path) -> None:
    """Write stub FACTORY_RULES.md and MISSION.md to the fake calc dir."""
    calc_dir = tmp_path / "calc"
    calc_dir.mkdir(parents=True, exist_ok=True)
    (calc_dir / "FACTORY_RULES.md").write_text(
        "# Factory Rules\n\nDo not touch protected files.\n",
        encoding="utf-8",
    )
    (calc_dir / "MISSION.md").write_text(
        "# Mission\n\nBuild a calculator.\n",
        encoding="utf-8",
    )


def _run_cli(
    monkeypatch: pytest.MonkeyPatch,
    gh: _FakeMergedPrsGh,
    factory: _CountingGovernanceFactory,
) -> dict[str, int]:
    """Drive the production CLI entry point: build_parser -> governance-judge run."""
    monkeypatch.setattr(judges_cli, "_github", gh)
    monkeypatch.setattr(judges_cli, "_model_client_factory", factory)

    parser = build_parser()
    args = parser.parse_args(["governance-judge", "run"])
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = args.func(args)
    assert rc == 0
    out: dict[str, int] = json.loads(buf.getvalue())
    return out


def test_governance_judge_cli_run_invokes_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep is invoked through the production CLI; results land in the DB."""
    _env_for(tmp_path, monkeypatch)
    _write_governance_docs(tmp_path)
    gh = _FakeMergedPrsGh()
    _seed_prs(gh)
    factory = _CountingGovernanceFactory()

    # First run: judges both PRs.
    out1 = _run_cli(monkeypatch, gh, factory)
    assert out1 == {"judged": 2, "skipped": 0, "errors": 0}
    assert factory.calls == 2

    # Verify rows in the real DB.
    db_path = Config.from_env().db_path
    with State(db_path) as state:
        assert len(state.list_governance_verdicts(21)) == 1
        assert len(state.list_governance_verdicts(22)) == 1
        row = state.get_governance_verdict(21, "h21")
        assert row is not None
        assert row["compliant"] is True
        assert abs(row["confidence"] - 0.92) < 1e-9

    # Second run at unchanged heads: idempotent no-op.
    out2 = _run_cli(monkeypatch, gh, factory)
    assert out2 == {"judged": 0, "skipped": 2, "errors": 0}
    assert factory.calls == 2  # no new model call

    # Verify row count unchanged.
    with State(db_path) as state:
        assert len(state.list_governance_verdicts(21)) == 1
        assert len(state.list_governance_verdicts(22)) == 1

    # Advance PR 21's head: it re-judges, 22 stays skipped.
    gh.merged_prs[0] = {"number": 21, "head_sha": "h21-v2"}
    out3 = _run_cli(monkeypatch, gh, factory)
    assert out3 == {"judged": 1, "skipped": 1, "errors": 0}
    assert factory.calls == 3

    with State(db_path) as state:
        assert len(state.list_governance_verdicts(21)) == 2
        row_v2 = state.get_governance_verdict(21, "h21-v2")
        assert row_v2 is not None


def test_governance_judge_cli_run_sweep_failure_returns_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """If the sweep raises, cmd_governance_judge_run surfaces it to stderr and returns 1."""
    _env_for(tmp_path, monkeypatch)

    def _boom(*_args: Any, **_kwargs: Any) -> dict[str, int]:
        raise RuntimeError("sweep exploded")

    monkeypatch.setattr(judges_cli, "_governance_sweep", _boom)

    parser = build_parser()
    args = parser.parse_args(["governance-judge", "run"])
    rc = args.func(args)
    assert rc == 1
    captured = capsys.readouterr()
    assert "governance-judge sweep failed" in captured.err
    assert "sweep exploded" in captured.err
