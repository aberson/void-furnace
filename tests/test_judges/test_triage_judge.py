"""Tests for void_furnace.judges.triage_judge.sweep (Phase J Step 3).

The idempotent needs-human triage sweep. These tests use INJECTED FAKES
(a fake ``gh_module`` exposing ``list_issues_by_label`` + the four
holdout-safe readers ``context.gather`` needs, plus a fake
``model_client_factory`` returning canned verdicts) against a real
:class:`State`, mirroring the recovery-sweep + J1/J2 fake-injection style.

Coverage:
  * a verdict row is persisted per un-triaged issue;
  * a SECOND sweep at unchanged head is a NO-OP (skipped == issue count,
    classify NOT called again -- tracked on the fake client factory);
  * a CHANGED head (the PR's ``headRefOid`` advances) re-triages -> new row;
  * the sweep posts NO comment / label (NO routing -- J3 contract);
  * one bad issue (gather/classify raises) is counted as an error and the
    sweep continues to the next issue;
  * a no-PR escalation (head_sha == "") is triaged once at "", skipped at ""
    on re-run (idempotent), then re-triaged when a PR appears (real head).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from void_furnace.judges import false_reject_backlog, triage_judge
from void_furnace.state import State
from void_furnace.types import RoleResult

# A canned verdict the fake model client emits as the JSON the J2 parser
# digs out of the (possibly preambled) response text. The DEFAULT is a
# false_reject -- which J4 must NOT route (that is J5) -- so the J3 sweep
# tests asserting ``gh.mutations == []`` stay green.
_VERDICT_JSON = json.dumps(
    {
        "bucket": "false_reject",
        "confidence": 0.9,
        "reasoning": "validator demanded a cross-seed artifact this seed does not own",
        "proposed_action": "reseed via proposer",
    }
)

# A mis_scope verdict ABOVE the routing threshold -> routes a single comment.
_MIS_SCOPE_PROPOSED_ACTION = "operator re-scope: split the keypad seed into add-only then full"
_MIS_SCOPE_JSON = json.dumps(
    {
        "bucket": "mis_scope",
        "confidence": 0.85,
        "reasoning": "the spec describes an obsolete two-number_input design that is too big",
        "proposed_action": _MIS_SCOPE_PROPOSED_ACTION,
    }
)

# A mis_scope verdict BELOW the routing threshold -> downgraded to genuine ->
# NO comment (the STORED verdict still says mis_scope / 0.4).
_LOW_CONF_MIS_SCOPE_JSON = json.dumps(
    {
        "bucket": "mis_scope",
        "confidence": 0.4,
        "reasoning": "maybe the spec is wrong but the signal is weak",
        "proposed_action": "operator re-scope",
    }
)

# A genuine verdict -> NO routing action.
_GENUINE_JSON = json.dumps(
    {
        "bucket": "genuine",
        "confidence": 0.8,
        "reasoning": "real ambiguity in the issue spec; needs a human decision",
        "proposed_action": "human decision required",
    }
)


class _FakeGh:
    """In-memory ``gh`` stub exposing exactly the surface the sweep +
    ``context.gather`` reach for.

    Tracks ANY mutating call (``add_label`` / ``remove_label`` /
    ``comment``) so a test can assert the sweep does NOT route. The
    ``head_for_issue`` map lets a test advance a PR head between sweeps.
    """

    def __init__(self) -> None:
        self.needs_human: list[dict[str, Any]] = []
        self.issue_by_number: dict[int, dict[str, Any]] = {}
        self.pr_for_issue: dict[int, dict[str, Any] | None] = {}
        self.head_for_issue: dict[int, str] = {}
        self.comments_by_pr: dict[int, list[dict[str, Any]]] = {}
        self.diff_by_pr: dict[int, str] = {}
        self.gather_raises_for: set[int] = set()
        # Routing-detection: any mutating call lands here.
        self.mutations: list[tuple[str, Any]] = []

    # -- read surface --------------------------------------------------

    def list_issues_by_label(self, repo: str, label: str) -> list[dict[str, Any]]:
        return list(self.needs_human)

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        if number in self.gather_raises_for:
            raise RuntimeError(f"boom (get_issue {number})")
        return self.issue_by_number[number]

    def get_pr_for_issue(self, repo: str, issue_number: int) -> dict[str, Any] | None:
        pr = self.pr_for_issue.get(issue_number)
        if pr is None:
            return None
        # Reflect the test-controlled current head so a test can advance it.
        pr = dict(pr)
        pr["headRefOid"] = self.head_for_issue.get(issue_number, pr.get("headRefOid", ""))
        return pr

    def get_pr_comments(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        return list(self.comments_by_pr.get(pr_number, []))

    def get_pr_diff(self, repo: str, pr_number: int) -> str:
        return self.diff_by_pr.get(pr_number, "")

    # -- mutating surface (must NOT be called by J3) -------------------

    def add_label(self, repo: str, number: int, label: str) -> None:
        self.mutations.append(("add_label", (number, label)))

    def remove_label(self, repo: str, number: int, label: str) -> None:
        self.mutations.append(("remove_label", (number, label)))

    def comment(self, repo: str, number: int, body: str) -> None:
        self.mutations.append(("comment", (number, body)))

    def close_issue(self, repo: str, number: int, comment_body: str | None = None) -> None:
        # J4 must NEVER close/reseed -- recorded so a test can assert it
        # stays uncalled across all routing buckets.
        self.mutations.append(("close_issue", (number, comment_body)))


class _FakeModelClient:
    """Returns a canned RoleResult whose stdout carries the verdict JSON."""

    def __init__(self, text: str = _VERDICT_JSON) -> None:
        self._text = text

    def invoke(self, prompt: str) -> RoleResult:
        return RoleResult(
            stdout=self._text,
            stderr="",
            exit_code=0,
            duration_s=0.01,
            token_usage=None,
            killed=False,
        )


class _CountingFactory:
    """A ``model_client_factory`` that counts how many times classify()
    constructed a client (== how many real LLM calls would fire).
    """

    def __init__(self, text: str = _VERDICT_JSON) -> None:
        self.calls = 0
        self._text = text

    def __call__(self) -> _FakeModelClient:
        self.calls += 1
        return _FakeModelClient(self._text)


def _issue(number: int) -> dict[str, Any]:
    return {
        "number": number,
        "title": f"issue {number}",
        "body": "implement the thing",
        "labels": [{"name": "factory:needs-human"}],
        "state": "open",
    }


def _seed_two_issues(gh: _FakeGh) -> None:
    """Two needs-human issues, each with an open PR at a known head."""
    for n, pr_num, head in ((101, 201, "headA"), (102, 202, "headB")):
        gh.needs_human.append(_issue(n))
        gh.issue_by_number[n] = _issue(n)
        gh.pr_for_issue[n] = {"number": pr_num, "headRefOid": head}
        gh.head_for_issue[n] = head
        gh.diff_by_pr[pr_num] = "--- a\n+++ b\n@@ -1 +1 @@\n-x\n+y\n"


# ---------------------------------------------------------------------
# (1) Persists a verdict row per un-triaged issue
# ---------------------------------------------------------------------


def test_sweep_persists_one_verdict_per_issue(tmp_path: Path) -> None:
    gh = _FakeGh()
    _seed_two_issues(gh)
    factory = _CountingFactory()

    with State(tmp_path / "state.db") as state:
        counts = triage_judge.sweep(
            state,
            gh,  # type: ignore[arg-type]
            "owner/repo",
            model_client_factory=factory,
        )

        assert counts == {"triaged": 2, "skipped": 0, "errors": 0}
        assert factory.calls == 2  # one classify per issue

        row_101 = state.get_triage_verdict(101, "headA")
        row_102 = state.get_triage_verdict(102, "headB")
        assert row_101 is not None
        assert row_101["bucket"] == "false_reject"
        assert row_101["confidence"] == 0.9
        assert row_102 is not None
        assert row_102["head_sha"] == "headB"

    # NO routing: no label / comment mutations.
    assert gh.mutations == []


# ---------------------------------------------------------------------
# (2) Second sweep at unchanged head is a no-op (idempotent)
# ---------------------------------------------------------------------


def test_second_sweep_unchanged_head_is_noop(tmp_path: Path) -> None:
    gh = _FakeGh()
    _seed_two_issues(gh)
    factory = _CountingFactory()

    with State(tmp_path / "state.db") as state:
        first = triage_judge.sweep(
            state,
            gh,
            "owner/repo",
            model_client_factory=factory,  # type: ignore[arg-type]
        )
        assert first["triaged"] == 2
        assert factory.calls == 2

        second = triage_judge.sweep(
            state,
            gh,
            "owner/repo",
            model_client_factory=factory,  # type: ignore[arg-type]
        )
        # All skipped; classify NOT called again.
        assert second == {"triaged": 0, "skipped": 2, "errors": 0}
        assert factory.calls == 2  # unchanged -- no new LLM calls

        # Still exactly one verdict row per (issue, head).
        assert len(state.list_triage_verdicts(101)) == 1
        assert len(state.list_triage_verdicts(102)) == 1


# ---------------------------------------------------------------------
# (3) A changed head re-triages -> new row
# ---------------------------------------------------------------------


def test_changed_head_retriages(tmp_path: Path) -> None:
    gh = _FakeGh()
    _seed_two_issues(gh)
    factory = _CountingFactory()

    with State(tmp_path / "state.db") as state:
        triage_judge.sweep(
            state,
            gh,
            "owner/repo",
            model_client_factory=factory,  # type: ignore[arg-type]
        )
        assert factory.calls == 2

        # Issue 101's PR gets a new fix-PR push: head advances.
        gh.head_for_issue[101] = "headA2"

        counts = triage_judge.sweep(
            state,
            gh,
            "owner/repo",
            model_client_factory=factory,  # type: ignore[arg-type]
        )
        # 101 re-triaged at the new head; 102 unchanged -> skipped.
        assert counts == {"triaged": 1, "skipped": 1, "errors": 0}
        assert factory.calls == 3  # one new classify for 101's new head

        # 101 now has TWO verdict rows (one per distinct head); the new
        # head has its own row.
        assert len(state.list_triage_verdicts(101)) == 2
        assert state.get_triage_verdict(101, "headA2") is not None
        assert state.get_triage_verdict(101, "headA") is not None


# ---------------------------------------------------------------------
# (4) One bad issue -> error counted, sweep continues
# ---------------------------------------------------------------------


def test_bad_issue_counted_and_sweep_continues(tmp_path: Path) -> None:
    gh = _FakeGh()
    _seed_two_issues(gh)
    # gather() for issue 101 raises (its get_issue blows up) -- the sweep
    # must count it as an error and still triage issue 102.
    gh.gather_raises_for.add(101)
    factory = _CountingFactory()

    with State(tmp_path / "state.db") as state:
        counts = triage_judge.sweep(
            state,
            gh,
            "owner/repo",
            model_client_factory=factory,  # type: ignore[arg-type]
        )
        assert counts == {"triaged": 1, "skipped": 0, "errors": 1}
        # 101 not persisted; 102 persisted.
        assert state.list_triage_verdicts(101) == []
        assert state.get_triage_verdict(102, "headB") is not None

    assert gh.mutations == []


# ---------------------------------------------------------------------
# (5) Non-int issue number in payload -> skipped as error, no crash
# ---------------------------------------------------------------------


def test_non_int_issue_number_is_skipped(tmp_path: Path) -> None:
    gh = _FakeGh()
    gh.needs_human.append({"number": "not-an-int", "title": "drift", "labels": []})
    factory = _CountingFactory()

    with State(tmp_path / "state.db") as state:
        counts = triage_judge.sweep(
            state,
            gh,
            "owner/repo",
            model_client_factory=factory,  # type: ignore[arg-type]
        )
        assert counts == {"triaged": 0, "skipped": 0, "errors": 1}
        assert factory.calls == 0


# ---------------------------------------------------------------------
# (6) Empty needs-human queue -> all-zero counts
# ---------------------------------------------------------------------


def test_empty_queue_is_all_zero(tmp_path: Path) -> None:
    gh = _FakeGh()
    factory = _CountingFactory()
    with State(tmp_path / "state.db") as state:
        counts = triage_judge.sweep(
            state,
            gh,
            "owner/repo",
            model_client_factory=factory,  # type: ignore[arg-type]
        )
    assert counts == {"triaged": 0, "skipped": 0, "errors": 0}
    assert factory.calls == 0


# ---------------------------------------------------------------------
# (7) No-PR escalation (head_sha == "") idempotency lifecycle
# ---------------------------------------------------------------------


def test_no_pr_issue_idempotent_at_empty_head_then_retriages_when_pr_appears(
    tmp_path: Path,
) -> None:
    """A needs-human escalation with NO open PR (coder killed pre-PR, or a
    triage-rejected issue) is a common shape -- every other test uses an
    issue WITH a PR. Lock the head_sha == "" idempotency lifecycle so a
    future regression (e.g. an `if ctx.pr_head_sha:` guard) can't silently
    break the no-PR path while passing all the with-PR tests.
    """
    gh = _FakeGh()
    gh.needs_human.append(_issue(301))
    gh.issue_by_number[301] = _issue(301)
    gh.pr_for_issue[301] = None  # no open PR -> ctx.pr_head_sha == ""
    factory = _CountingFactory()

    with State(tmp_path / "state.db") as state:
        # 1) First sweep: classified once, keyed at the empty head.
        first = triage_judge.sweep(state, gh, "owner/repo", model_client_factory=factory)  # type: ignore[arg-type]
        assert first == {"triaged": 1, "skipped": 0, "errors": 0}
        assert factory.calls == 1
        row = state.get_triage_verdict(301, "")
        assert row is not None
        assert row["head_sha"] == ""

        # 2) Re-run, still no PR: skipped at "" -- idempotent, no new LLM call.
        second = triage_judge.sweep(state, gh, "owner/repo", model_client_factory=factory)  # type: ignore[arg-type]
        assert second == {"triaged": 0, "skipped": 1, "errors": 0}
        assert factory.calls == 1
        assert len(state.list_triage_verdicts(301)) == 1

        # 3) A fix-PR now appears (real head) -> re-triaged at the new head;
        #    the "" row and the real-head row coexist.
        gh.pr_for_issue[301] = {"number": 401, "headRefOid": "head301"}
        gh.head_for_issue[301] = "head301"
        gh.diff_by_pr[401] = "--- a\n+++ b\n@@ -1 +1 @@\n-x\n+y\n"
        third = triage_judge.sweep(state, gh, "owner/repo", model_client_factory=factory)  # type: ignore[arg-type]
        assert third == {"triaged": 1, "skipped": 0, "errors": 0}
        assert factory.calls == 2
        assert state.get_triage_verdict(301, "head301") is not None
        assert len(state.list_triage_verdicts(301)) == 2

    assert gh.mutations == []  # still no routing


# ---------------------------------------------------------------------
# J4 ROUTING
# ---------------------------------------------------------------------


def _seed_one_issue(gh: _FakeGh, number: int = 101, pr_num: int = 201, head: str = "headA") -> None:
    """One needs-human issue with an open PR at a known head."""
    gh.needs_human.append(_issue(number))
    gh.issue_by_number[number] = _issue(number)
    gh.pr_for_issue[number] = {"number": pr_num, "headRefOid": head}
    gh.head_for_issue[number] = head
    gh.diff_by_pr[pr_num] = "--- a\n+++ b\n@@ -1 +1 @@\n-x\n+y\n"


def _comments_on(gh: _FakeGh, issue_number: int) -> list[tuple[str, Any]]:
    return [m for m in gh.mutations if m[0] == "comment" and m[1][0] == issue_number]


def test_mis_scope_routes_one_comment_and_is_idempotent(tmp_path: Path) -> None:
    """A mis_scope verdict (confidence >= 0.6) posts EXACTLY ONE comment on
    the issue. A re-run skips the already-triaged (issue, head) -> NO second
    comment (idempotent via the J3 verdict-store skip, not a comment scan).
    """
    gh = _FakeGh()
    _seed_one_issue(gh)
    factory = _CountingFactory(text=_MIS_SCOPE_JSON)

    with State(tmp_path / "state.db") as state:
        first = triage_judge.sweep(
            state,
            gh,
            "owner/repo",
            model_client_factory=factory,  # type: ignore[arg-type]
        )
        assert first == {"triaged": 1, "skipped": 0, "errors": 0}

        comments = _comments_on(gh, 101)
        assert len(comments) == 1
        body = comments[0][1][1]
        # Body carries the proposed_action, the marker, and the no-reseed line.
        assert _MIS_SCOPE_PROPOSED_ACTION in body
        assert "<!-- factory:triage-judge head=headA -->" in body
        assert "no automatic reseed has been performed" in body

        # Only a comment -- never a label or a close.
        assert all(m[0] == "comment" for m in gh.mutations)

        # Re-run at the unchanged head: skipped -> no second comment.
        second = triage_judge.sweep(
            state,
            gh,
            "owner/repo",
            model_client_factory=factory,  # type: ignore[arg-type]
        )
        assert second == {"triaged": 0, "skipped": 1, "errors": 0}

    # Exactly one comment across BOTH sweeps (idempotent).
    assert len(_comments_on(gh, 101)) == 1


def test_genuine_routes_nothing(tmp_path: Path) -> None:
    """A genuine verdict -> NO comment, NO label, NO close."""
    gh = _FakeGh()
    _seed_one_issue(gh)
    factory = _CountingFactory(text=_GENUINE_JSON)

    with State(tmp_path / "state.db") as state:
        counts = triage_judge.sweep(
            state,
            gh,
            "owner/repo",
            model_client_factory=factory,  # type: ignore[arg-type]
        )
        assert counts == {"triaged": 1, "skipped": 0, "errors": 0}
        # Verdict IS recorded for the UI; the issue stays at needs-human.
        row = state.get_triage_verdict(101, "headA")
        assert row is not None
        assert row["bucket"] == "genuine"

    assert gh.mutations == []


def test_low_confidence_mis_scope_downgraded_to_genuine_routes_nothing(tmp_path: Path) -> None:
    """A mis_scope verdict BELOW the threshold (0.4) is treated as genuine
    for ROUTING (no comment), but the STORED verdict keeps its true bucket
    (mis_scope) + confidence (0.4) -- store the truth, route conservatively.
    """
    gh = _FakeGh()
    _seed_one_issue(gh)
    factory = _CountingFactory(text=_LOW_CONF_MIS_SCOPE_JSON)

    with State(tmp_path / "state.db") as state:
        counts = triage_judge.sweep(
            state,
            gh,
            "owner/repo",
            model_client_factory=factory,  # type: ignore[arg-type]
        )
        assert counts == {"triaged": 1, "skipped": 0, "errors": 0}

        # No comment: routing was downgraded to genuine by the threshold.
        assert _comments_on(gh, 101) == []

        # But the STORED verdict keeps the TRUE bucket + confidence.
        row = state.get_triage_verdict(101, "headA")
        assert row is not None
        assert row["bucket"] == "mis_scope"
        assert row["confidence"] == 0.4

    assert gh.mutations == []


def test_routing_confidence_boundary(tmp_path: Path) -> None:
    """The routing gate is ``confidence < ROUTING_CONFIDENCE_THRESHOLD`` (0.6):
    a mis_scope at EXACTLY 0.6 routes a comment; at 0.59 it is downgraded to
    genuine (no comment). Locks the boundary against a ``<`` -> ``<=``
    regression that every other routing test (0.85 / 0.4) would miss.
    """

    def _mis_scope_json(confidence: float) -> str:
        return json.dumps(
            {
                "bucket": "mis_scope",
                "confidence": confidence,
                "reasoning": "boundary check",
                "proposed_action": "operator re-scope",
            }
        )

    # At the threshold (0.6): NOT downgraded -> routes exactly one comment.
    gh_at = _FakeGh()
    _seed_one_issue(gh_at)
    at_factory = _CountingFactory(text=_mis_scope_json(0.6))
    with State(tmp_path / "at.db") as state:
        triage_judge.sweep(
            state,
            gh_at,
            "owner/repo",
            model_client_factory=at_factory,  # type: ignore[arg-type]
        )
    assert len(_comments_on(gh_at, 101)) == 1

    # Just below (0.59): downgraded to genuine -> no comment.
    gh_below = _FakeGh()
    _seed_one_issue(gh_below)
    below_factory = _CountingFactory(text=_mis_scope_json(0.59))
    with State(tmp_path / "below.db") as state:
        triage_judge.sweep(
            state,
            gh_below,
            "owner/repo",
            model_client_factory=below_factory,  # type: ignore[arg-type]
        )
    assert _comments_on(gh_below, 101) == []


def test_false_reject_routes_nothing_in_j4(tmp_path: Path) -> None:
    """A false_reject verdict (the J3 default) -> NO comment in J4 (its
    backlog/proposer feed is J5). Confirms J4 leaves false_reject untouched
    and the existing J3 tests stay valid.
    """
    gh = _FakeGh()
    _seed_one_issue(gh)
    factory = _CountingFactory()  # default == false_reject

    with State(tmp_path / "state.db") as state:
        counts = triage_judge.sweep(
            state,
            gh,
            "owner/repo",
            model_client_factory=factory,  # type: ignore[arg-type]
        )
        assert counts == {"triaged": 1, "skipped": 0, "errors": 0}
        row = state.get_triage_verdict(101, "headA")
        assert row is not None
        assert row["bucket"] == "false_reject"

    assert gh.mutations == []


def test_no_bucket_closes_or_reseeds(tmp_path: Path) -> None:
    """Across mis_scope / genuine / false_reject, close_issue is NEVER
    called -- J4 routes (a comment at most) but never closes or reseeds.
    """
    for canned in (_MIS_SCOPE_JSON, _GENUINE_JSON, _VERDICT_JSON):
        gh = _FakeGh()
        _seed_one_issue(gh)
        factory = _CountingFactory(text=canned)
        with State(tmp_path / f"state-{abs(hash(canned))}.db") as state:
            triage_judge.sweep(
                state,
                gh,
                "owner/repo",
                model_client_factory=factory,  # type: ignore[arg-type]
            )
        # No close (and no label) for any bucket.
        assert not any(m[0] == "close_issue" for m in gh.mutations)
        assert not any(m[0] in ("add_label", "remove_label") for m in gh.mutations)


def test_route_failure_does_not_crash_sweep_or_lose_verdict(tmp_path: Path) -> None:
    """If the routing comment raises (gh error), the sweep logs + swallows it:
    the recorded verdict persists and the sweep counts the issue as triaged.
    """
    gh = _FakeGh()
    _seed_one_issue(gh)

    def _boom(repo: str, number: int, body: str) -> None:
        raise RuntimeError("gh comment failed")

    gh.comment = _boom  # type: ignore[method-assign]
    factory = _CountingFactory(text=_MIS_SCOPE_JSON)

    with State(tmp_path / "state.db") as state:
        counts = triage_judge.sweep(
            state,
            gh,
            "owner/repo",
            model_client_factory=factory,  # type: ignore[arg-type]
        )
        # Verdict still recorded; issue still counted as triaged.
        assert counts == {"triaged": 1, "skipped": 0, "errors": 0}
        assert state.get_triage_verdict(101, "headA") is not None


# ---------------------------------------------------------------------
# J5 FALSE-REJECT BACKLOG
# ---------------------------------------------------------------------


def _backlog_files(backlog_dir: Path) -> list[Path]:
    return sorted(backlog_dir.glob("*.md")) if backlog_dir.is_dir() else []


def test_false_reject_with_backlog_dir_writes_one_finding(tmp_path: Path) -> None:
    """A false_reject verdict (confidence >= 0.6) WITH a backlog dir writes
    EXACTLY one holdout-safe finding whose issue_number/reasoning match.
    """
    gh = _FakeGh()
    _seed_one_issue(gh)
    factory = _CountingFactory()  # default == false_reject @ 0.9
    backlog = tmp_path / "false_rejects"

    with State(tmp_path / "state.db") as state:
        counts = triage_judge.sweep(
            state,
            gh,
            "owner/repo",
            model_client_factory=factory,  # type: ignore[arg-type]
            false_reject_backlog_dir=backlog,
        )
        assert counts == {"triaged": 1, "skipped": 0, "errors": 0}
        # The verdict is still recorded for the UI.
        row = state.get_triage_verdict(101, "headA")
        assert row is not None
        assert row["bucket"] == "false_reject"

    files = _backlog_files(backlog)
    assert len(files) == 1
    finding = false_reject_backlog.read_findings(backlog)[0]
    assert finding.issue_number == 101
    assert finding.head_sha == "headA"
    assert finding.confidence == 0.9
    assert "cross-seed artifact" in finding.reasoning

    # Backlog is NOT a gh mutation -- still no routing on the target repo.
    assert gh.mutations == []


def test_false_reject_without_backlog_dir_writes_nothing(tmp_path: Path) -> None:
    """The existing J4 contract: a false_reject WITHOUT a backlog dir writes
    NO file -- the verdict is stored, gh.mutations stays empty.
    """
    gh = _FakeGh()
    _seed_one_issue(gh)
    factory = _CountingFactory()  # default == false_reject

    with State(tmp_path / "state.db") as state:
        counts = triage_judge.sweep(
            state,
            gh,
            "owner/repo",
            model_client_factory=factory,  # type: ignore[arg-type]
            # no false_reject_backlog_dir
        )
        assert counts == {"triaged": 1, "skipped": 0, "errors": 0}
        assert state.get_triage_verdict(101, "headA") is not None

    # No backlog dir was even created (write_finding never reached).
    assert not (tmp_path / "false_rejects").exists()
    assert gh.mutations == []


def test_low_confidence_false_reject_writes_no_finding(tmp_path: Path) -> None:
    """A false_reject BELOW the routing threshold (0.4) is downgraded to
    genuine BEFORE the false_reject branch -> NO finding, even with a backlog
    dir. The STORED verdict still keeps its true bucket (false_reject / 0.4).
    """
    gh = _FakeGh()
    _seed_one_issue(gh)
    low_conf_json = json.dumps(
        {
            "bucket": "false_reject",
            "confidence": 0.4,
            "reasoning": "weak signal of a gate error",
            "proposed_action": "maybe loosen the gate",
        }
    )
    factory = _CountingFactory(text=low_conf_json)
    backlog = tmp_path / "false_rejects"

    with State(tmp_path / "state.db") as state:
        counts = triage_judge.sweep(
            state,
            gh,
            "owner/repo",
            model_client_factory=factory,  # type: ignore[arg-type]
            false_reject_backlog_dir=backlog,
        )
        assert counts == {"triaged": 1, "skipped": 0, "errors": 0}
        row = state.get_triage_verdict(101, "headA")
        assert row is not None
        # Stored verdict keeps the TRUE bucket + confidence.
        assert row["bucket"] == "false_reject"
        assert row["confidence"] == 0.4

    # Downgraded to genuine for routing -> no finding written.
    assert _backlog_files(backlog) == []
    assert gh.mutations == []


def test_false_reject_backlog_is_idempotent(tmp_path: Path) -> None:
    """A re-run skips the already-triaged (issue, head) (J3) -> still ONE
    finding, no duplicate write.
    """
    gh = _FakeGh()
    _seed_one_issue(gh)
    factory = _CountingFactory()  # default == false_reject
    backlog = tmp_path / "false_rejects"

    with State(tmp_path / "state.db") as state:
        first = triage_judge.sweep(
            state,
            gh,
            "owner/repo",
            model_client_factory=factory,  # type: ignore[arg-type]
            false_reject_backlog_dir=backlog,
        )
        assert first == {"triaged": 1, "skipped": 0, "errors": 0}
        assert len(_backlog_files(backlog)) == 1

        # Re-run at unchanged head: skipped before routing -> no new finding.
        second = triage_judge.sweep(
            state,
            gh,
            "owner/repo",
            model_client_factory=factory,  # type: ignore[arg-type]
            false_reject_backlog_dir=backlog,
        )
        assert second == {"triaged": 0, "skipped": 1, "errors": 0}

    assert len(_backlog_files(backlog)) == 1
