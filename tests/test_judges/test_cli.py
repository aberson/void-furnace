"""Integration test: the ``triage-judge run`` production CLI end-to-end (Phase J Step 3).

Per ``dev/.claude/rules/code-quality.md`` § "New components require an
integration test through the production caller", this exercises the J3
sweep THROUGH its production CLI entry point -- the argparse tree built by
:func:`void_furnace.main.build_parser` -> ``triage-judge run`` ->
``judges_cli.cmd_run`` -> ``triage_judge.sweep`` -> ``classify`` -> the
verdict store. Only the two real-world seams are faked: ``cli._github`` (a
fake gh module) and ``cli._model_client_factory`` (a canned-verdict client).
Config is pointed at a tmp db via the ``VF_*`` env vars
``Config.from_env`` reads (mirroring ``tests/test_autoresearch/test_cli.py``).

If a future refactor severs the wire (CLI stops calling the sweep, the
sweep stops reaching classify, or the verdict store stops persisting), this
test fails where a unit test of the sweep alone would not (the
silent-wiring lesson: integration-test through the production caller).

Asserts:
  * a verdict row is persisted per un-triaged issue (read back via
    ``state.list_triage_verdicts``);
  * a SECOND ``run`` at unchanged head is a no-op (idempotent -- same row
    count, no new LLM calls);
  * a CHANGED head re-triages (a new row appears);
  * J4 ROUTING fires end-to-end through the production CLI: the canned
    verdict is ``mis_scope`` (confidence 0.75 >= the routing threshold), so
    each newly-classified issue gets EXACTLY ONE operator-facing re-scope
    comment, and a skipped re-run posts no further comment (idempotent --
    a re-triage at a new head posts one more for that head). No close /
    label is ever emitted.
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
from void_furnace.judges import false_reject_backlog
from void_furnace.main import build_parser
from void_furnace.state import State
from void_furnace.types import RoleResult

_VERDICT_JSON = json.dumps(
    {
        "bucket": "mis_scope",
        "confidence": 0.75,
        "reasoning": "the seed spec describes an obsolete two-input design",
        "proposed_action": "operator re-scope",
    }
)


class _FakeGh:
    """Fake gh module: read surface for the sweep + ``context.gather``;
    records any mutating call so the test can assert NO routing.
    """

    def __init__(self) -> None:
        self.needs_human: list[dict[str, Any]] = []
        self.issue_by_number: dict[int, dict[str, Any]] = {}
        self.pr_for_issue: dict[int, dict[str, Any] | None] = {}
        self.head_for_issue: dict[int, str] = {}
        self.mutations: list[tuple[str, Any]] = []

    def list_issues_by_label(self, repo: str, label: str) -> list[dict[str, Any]]:
        return list(self.needs_human)

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        return self.issue_by_number[number]

    def get_pr_for_issue(self, repo: str, issue_number: int) -> dict[str, Any] | None:
        pr = self.pr_for_issue.get(issue_number)
        if pr is None:
            return None
        pr = dict(pr)
        pr["headRefOid"] = self.head_for_issue.get(issue_number, pr.get("headRefOid", ""))
        return pr

    def get_pr_comments(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        return []

    def get_pr_diff(self, repo: str, pr_number: int) -> str:
        return ""

    def add_label(self, repo: str, number: int, label: str) -> None:
        self.mutations.append(("add_label", (number, label)))

    def remove_label(self, repo: str, number: int, label: str) -> None:
        self.mutations.append(("remove_label", (number, label)))

    def comment(self, repo: str, number: int, body: str) -> None:
        self.mutations.append(("comment", (number, body)))

    def close_issue(self, repo: str, number: int, comment_body: str | None = None) -> None:
        self.mutations.append(("close_issue", (number, comment_body)))


class _CountingFactory:
    """Canned-verdict ``model_client_factory`` counting client constructions."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> Any:
        self.calls += 1

        class _Client:
            def invoke(self, prompt: str) -> RoleResult:
                return RoleResult(
                    stdout=_VERDICT_JSON,
                    stderr="",
                    exit_code=0,
                    duration_s=0.01,
                    token_usage=None,
                    killed=False,
                )

        return _Client()


def _env_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point Config at tmp_path so the CLI never touches real substrate state."""
    monkeypatch.setenv("VF_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("VF_TELEMETRY_DIR", str(tmp_path / "telemetry"))
    monkeypatch.setenv("VF_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("VF_LOCK_DIR", str(tmp_path / "lock"))
    monkeypatch.setenv("VF_TARGET_REPO", "owner/target")


def _seed(gh: _FakeGh) -> None:
    for n, pr_num, head in ((11, 91, "h11"), (12, 92, "h12")):
        issue = {
            "number": n,
            "title": f"issue {n}",
            "body": "do the thing",
            "labels": [{"name": "factory:needs-human"}],
            "state": "open",
        }
        gh.needs_human.append(issue)
        gh.issue_by_number[n] = issue
        gh.pr_for_issue[n] = {"number": pr_num, "headRefOid": head}
        gh.head_for_issue[n] = head


def _run_cli(
    monkeypatch: pytest.MonkeyPatch, gh: _FakeGh, factory: _CountingFactory
) -> dict[str, int]:
    """Drive the production CLI entry point: build_parser -> triage-judge run."""
    monkeypatch.setattr(judges_cli, "_github", gh)
    monkeypatch.setattr(judges_cli, "_model_client_factory", factory)

    parser = build_parser()
    args = parser.parse_args(["triage-judge", "run"])
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = args.func(args)
    assert rc == 0
    out: dict[str, int] = json.loads(buf.getvalue())
    return out


def test_triage_judge_run_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _env_for(tmp_path, monkeypatch)
    gh = _FakeGh()
    _seed(gh)
    factory = _CountingFactory()

    def _comment_count() -> int:
        return sum(1 for m in gh.mutations if m[0] == "comment")

    # First run: classifies + persists both issues, and (J4) routes each
    # mis_scope verdict through the production CLI -> one comment per issue.
    out1 = _run_cli(monkeypatch, gh, factory)
    assert out1 == {"triaged": 2, "skipped": 0, "errors": 0}
    assert factory.calls == 2
    assert _comment_count() == 2  # one re-scope comment per mis_scope issue

    # Verify the rows landed in the real db Config points at.
    db_path = Config.from_env().db_path
    with State(db_path) as state:
        assert len(state.list_triage_verdicts(11)) == 1
        assert len(state.list_triage_verdicts(12)) == 1
        row = state.get_triage_verdict(11, "h11")
        assert row is not None
        assert row["bucket"] == "mis_scope"

    # Second run at unchanged heads: idempotent no-op (no new LLM calls, and
    # -- because the issues are skipped before routing -- no new comments).
    out2 = _run_cli(monkeypatch, gh, factory)
    assert out2 == {"triaged": 0, "skipped": 2, "errors": 0}
    assert factory.calls == 2
    assert _comment_count() == 2  # unchanged -- routing fires only on classify
    with State(db_path) as state:
        assert len(state.list_triage_verdicts(11)) == 1
        assert len(state.list_triage_verdicts(12)) == 1

    # Advance issue 11's PR head: it re-triages, 12 stays skipped. The new
    # classification routes one more comment (for the new head).
    gh.head_for_issue[11] = "h11-v2"
    out3 = _run_cli(monkeypatch, gh, factory)
    assert out3 == {"triaged": 1, "skipped": 1, "errors": 0}
    assert factory.calls == 3
    assert _comment_count() == 3  # +1 for issue 11's new head
    with State(db_path) as state:
        assert len(state.list_triage_verdicts(11)) == 2  # new row at the new head
        assert state.get_triage_verdict(11, "h11-v2") is not None

    # The only routing action is a comment -- NEVER a close or a label.
    # (Explicit guard: robust even if the comment list were empty.)
    assert not any(m[0] in ("close_issue", "add_label", "remove_label") for m in gh.mutations)
    assert all(m[0] == "comment" for m in gh.mutations)


_FALSE_REJECT_VERDICT_JSON = json.dumps(
    {
        "bucket": "false_reject",
        "confidence": 0.9,
        "reasoning": "the validator demanded a cross-seed artifact this seed does not own",
        "proposed_action": "loosen the content-artifact preflight",
    }
)


class _FalseRejectFactory:
    """Canned-verdict factory returning a FALSE_REJECT verdict (>= threshold).

    Counts client constructions so the test can assert idempotency means NO
    new LLM call on a re-run.
    """

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> Any:
        self.calls += 1

        class _Client:
            def invoke(self, prompt: str) -> RoleResult:
                return RoleResult(
                    stdout=_FALSE_REJECT_VERDICT_JSON,
                    stderr="",
                    exit_code=0,
                    duration_s=0.01,
                    token_usage=None,
                    killed=False,
                )

        return _Client()


def test_triage_judge_run_false_reject_writes_backlog_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The DOMINANT production branch -- false_reject -> backlog write -- end-to-end.

    Per ``dev/.claude/rules/code-quality.md`` § "New components require an
    integration test through the production caller": the default seed verdict
    is ``false_reject``, so this is the most-common branch and must be tested
    through the production CLI (``build_parser -> triage-judge run ->
    cmd_run -> sweep -> _route -> false_reject_backlog.write_finding``), not
    just at the ``sweep(...)`` unit layer.

    HERMETIC: ``VF_HARNESS_DIR`` is pointed at a tmp dir so ``cmd_run``'s
    ``_harness_root()`` resolves the false-reject backlog under tmp -- the
    real repo harness is never touched (mirroring how ``_env_for`` points
    Config's state dir at tmp).

    Asserts:
      * after one ``run``, EXACTLY one finding file per false_reject issue
        exists under ``<tmp_harness>/false_rejects/*.md`` with the expected
        issue_number / reasoning;
      * a SECOND ``run`` at unchanged heads is idempotent -- still the same
        finding files, no new LLM call, no new files;
      * NO gh comment / close / label was emitted (false_reject routes to the
        filesystem backlog, not an operator comment).
    """
    _env_for(tmp_path, monkeypatch)
    # Point the harness root (and thus the false-reject backlog) at tmp so the
    # write stays hermetic -- never the real repo's harness/.
    harness_root = tmp_path / "harness"
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_root))
    backlog_dir = harness_root / "false_rejects"

    gh = _FakeGh()
    _seed(gh)  # issues 11 (head h11) + 12 (head h12), each with an open PR
    factory = _FalseRejectFactory()

    out1 = _run_cli(monkeypatch, gh, factory)
    assert out1 == {"triaged": 2, "skipped": 0, "errors": 0}
    assert factory.calls == 2

    # One finding file per false_reject issue, under the tmp backlog dir.
    files = sorted(backlog_dir.glob("*.md"))
    assert len(files) == 2

    findings = false_reject_backlog.read_findings(backlog_dir)
    assert len(findings) == 2
    by_issue = {f.issue_number: f for f in findings}
    assert set(by_issue) == {11, 12}
    for f in findings:
        assert f.reasoning == (
            "the validator demanded a cross-seed artifact this seed does not own"
        )
        assert f.proposed_action == "loosen the content-artifact preflight"
        assert f.confidence == 0.9
    # head_sha threaded through from the PR head the verdict was for.
    assert by_issue[11].head_sha == "h11"
    assert by_issue[12].head_sha == "h12"

    # Second run at unchanged heads: idempotent. No new LLM call, no new file.
    out2 = _run_cli(monkeypatch, gh, factory)
    assert out2 == {"triaged": 0, "skipped": 2, "errors": 0}
    assert factory.calls == 2  # no new classification
    assert sorted(backlog_dir.glob("*.md")) == files  # no new finding file

    # false_reject routes to the backlog ONLY -- never a comment / close / label.
    assert gh.mutations == []


def test_triage_judge_run_internal_error_returns_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """If the sweep raises, cmd_run surfaces it to stderr and returns 1."""
    _env_for(tmp_path, monkeypatch)

    def _boom(*_args: Any, **_kwargs: Any) -> dict[str, int]:
        raise RuntimeError("sweep exploded")

    monkeypatch.setattr(judges_cli, "_sweep", _boom)

    parser = build_parser()
    args = parser.parse_args(["triage-judge", "run"])
    rc = args.func(args)
    assert rc == 1
    captured = capsys.readouterr()
    assert "triage-judge sweep failed" in captured.err
    assert "sweep exploded" in captured.err
