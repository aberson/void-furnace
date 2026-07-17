"""Integration test: ``void_furnace ui-judge run`` production CLI end-to-end.

Per ``dev/.claude/rules/code-quality.md`` § "New components require an
integration test through the production caller": this exercises the OMR10
sweep THROUGH its production CLI entry point:

  ``build_parser -> ui-judge run -> cmd_ui_judge_run ->
    ui_visual_judge.sweep -> classify -> state.record_ui_verdict``

Only the two real-world seams are faked:

  ``cli._github``              -- fake gh module (returns canned merged PRs)
  ``cli._model_client_factory`` -- canned-verdict VL client

Config is pointed at a tmp db via ``VF_*`` env vars.

If a future refactor severs the wire (CLI stops calling the sweep, the
sweep stops reaching classify, or the ui_verdicts store stops persisting),
this test fails where a unit test of the sweep alone would not.

Asserts:
  * a ui_verdict row is persisted per judged PR (read back via
    ``state.list_ui_verdicts``);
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
        "layout_ok": True,
        "usability_score": 0.85,
        "issues": [],
        "reasoning": "clean calculator layout",
        "confidence": 0.9,
    }
)


class _FakeMergedPrsGh:
    """Fake gh module: returns a list of merged PRs; no write surface needed."""

    def __init__(self) -> None:
        self.merged_prs: list[dict[str, Any]] = []

    def list_merged_prs(self, repo: str) -> list[dict[str, Any]]:  # noqa: ARG002
        return list(self.merged_prs)


class _CountingVlFactory:
    """Canned-verdict VL model_client_factory that counts client constructions."""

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
    # Point target repo path at tmp so gather() has somewhere to look.
    monkeypatch.setenv("VF_TARGET_REPO_PATH", str(tmp_path / "calc"))


def _seed_prs(gh: _FakeMergedPrsGh) -> None:
    """Add two merged PRs with distinct heads."""
    gh.merged_prs.append({"number": 11, "head_sha": "h11"})
    gh.merged_prs.append({"number": 12, "head_sha": "h12"})


def _run_cli(
    monkeypatch: pytest.MonkeyPatch,
    gh: _FakeMergedPrsGh,
    factory: _CountingVlFactory,
    *,
    mock_gather: bool = True,
    tmp_path: Path | None = None,
) -> dict[str, int]:
    """Drive the production CLI entry point: build_parser -> ui-judge run."""
    monkeypatch.setattr(judges_cli, "_github", gh)
    monkeypatch.setattr(judges_cli, "_model_client_factory", factory)

    # Monkeypatch ui_visual_judge.gather to return a fake PNG path so no
    # real Streamlit launch is attempted (no streamlit on CI).
    if mock_gather:
        import void_furnace.judges.ui_visual_judge as uv

        if tmp_path is not None:
            fake_png = tmp_path / "fake_root.png"
            fake_png.write_bytes(b"\x89PNG fake")
        else:
            fake_png = Path("/tmp/fake_root.png")

        monkeypatch.setattr(uv, "gather", lambda *_a, **_k: [fake_png])

    parser = build_parser()
    args = parser.parse_args(["ui-judge", "run"])
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = args.func(args)
    assert rc == 0
    out: dict[str, int] = json.loads(buf.getvalue())
    return out


def test_ui_judge_cli_run_invokes_sweep(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The sweep is invoked through the production CLI; results land in the DB."""
    _env_for(tmp_path, monkeypatch)
    gh = _FakeMergedPrsGh()
    _seed_prs(gh)
    factory = _CountingVlFactory()

    # First run: judges both PRs.
    out1 = _run_cli(monkeypatch, gh, factory, tmp_path=tmp_path)
    assert out1 == {"judged": 2, "skipped": 0, "errors": 0}
    assert factory.calls == 2

    # Verify rows in the real DB.
    db_path = Config.from_env().db_path
    with State(db_path) as state:
        assert len(state.list_ui_verdicts(11)) == 1
        assert len(state.list_ui_verdicts(12)) == 1
        row = state.get_ui_verdict(11, "h11")
        assert row is not None
        assert row["layout_ok"] is True
        assert abs(row["usability_score"] - 0.85) < 1e-9

    # Second run at unchanged heads: idempotent no-op.
    out2 = _run_cli(monkeypatch, gh, factory, tmp_path=tmp_path)
    assert out2 == {"judged": 0, "skipped": 2, "errors": 0}
    assert factory.calls == 2  # no new model call

    # Verify row count unchanged.
    with State(db_path) as state:
        assert len(state.list_ui_verdicts(11)) == 1
        assert len(state.list_ui_verdicts(12)) == 1

    # Advance PR 11's head: it re-judges, 12 stays skipped.
    gh.merged_prs[0] = {"number": 11, "head_sha": "h11-v2"}
    out3 = _run_cli(monkeypatch, gh, factory, tmp_path=tmp_path)
    assert out3 == {"judged": 1, "skipped": 1, "errors": 0}
    assert factory.calls == 3

    with State(db_path) as state:
        assert len(state.list_ui_verdicts(11)) == 2
        row_v2 = state.get_ui_verdict(11, "h11-v2")
        assert row_v2 is not None


def test_ui_judge_cli_run_sweep_failure_returns_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """If the sweep raises, cmd_ui_judge_run surfaces it to stderr and returns 1."""
    _env_for(tmp_path, monkeypatch)

    def _boom(*_args: Any, **_kwargs: Any) -> dict[str, int]:
        raise RuntimeError("sweep exploded")

    monkeypatch.setattr(judges_cli, "_ui_sweep", _boom)

    parser = build_parser()
    args = parser.parse_args(["ui-judge", "run"])
    rc = args.func(args)
    assert rc == 1
    captured = capsys.readouterr()
    assert "ui-judge sweep failed" in captured.err
    assert "sweep exploded" in captured.err
