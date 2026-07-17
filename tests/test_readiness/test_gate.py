"""Tests for the readiness intake gate (Phase RG Steps 3-4).

Covers :func:`void_furnace.readiness.gate.run_readiness_gate` and its helpers:

- escalation of the INTRACTABLE / BLOCKED buckets to ``factory:needs-human``
  (label swap + recorded transitions + comment),
- auto-enrichment of ENRICHABLE (Step 4): body rewritten in-place with the
  deterministic clause appended + a provenance comment, the issue kept
  ``factory:accepted`` the entire time (no transient label -- crash-safe),
  loop-prevention success marker,
- the scope-narrowing guard (:func:`_enrichment_is_safe`: additive-only + no
  protected-file reference) and its gate-level escalation fallback,
- the loop guard (already-enriched + still ENRICHABLE -> escalate),
- the enrichment attempt cap (repeated body-edit failure -> escalate, no
  provenance-comment spam) and the single-transient-failure retry path,
- admission of TRACTABLE (leaves accepted, records the verdict),
- idempotency (a second call on an already-escalated issue is a no-op that
  reconciles a leftover accepted marker), and
- the HOLDOUT boundary (the gate's only input is the issue spec: title + body).

The gate makes ZERO model calls: ``DeterministicReadinessJudge`` is the pure
rule classifier, so these tests need no subprocess / OAuth stub.
"""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

import pytest

from void_furnace import labels, policy
from void_furnace.readiness import gate as gate_module
from void_furnace.readiness.gate import (
    _ENRICHMENT_ATTEMPT_CAP,
    _ENRICHMENT_MARKER,
    _enrichment_is_safe,
    run_readiness_gate,
    spec_hash,
    spec_text_from_issue,
)
from void_furnace.readiness.judge import ENRICHMENT_STRICT_MYPY
from void_furnace.readiness.verdict import ReadinessVerdict
from void_furnace.state import State

# Specs crafted to trigger each deterministic-judge rule (order: streamlit ->
# depends-on-blocking -> strict-mypy-annotation-gap -> tractable). See
# void_furnace/readiness/judge.py for the rule bodies.
_INTRACTABLE_SPEC = "Build a Streamlit UI page rendering the calculator result."
_BLOCKED_SPEC = "Add the identity test. This depends on the ui module, which is not yet merged."
_ENRICHABLE_SPEC = "Implement a subtract(a, b) helper in ops.py."  # no annotation clause
_TRACTABLE_SPEC = "Implement subtract(a: int, b: int) -> int in ops.py; fully annotated."


class FakeGh:
    """Stateful in-memory ``gh`` stub for the readiness gate.

    ``get_issue`` reflects the CURRENT label set (mutated by add/remove_label),
    so a second gate call sees the escalation the first call performed -- the
    realistic shape ``gh issue view --json number,title,body,labels,state``
    returns.
    """

    def __init__(
        self,
        number: int,
        title: str,
        body: str,
        label_names: set[str] | None = None,
        edit_failures: int = 0,
    ) -> None:
        self.number = number
        self.title = title
        self.body = body
        self.labels: set[str] = {labels.ACCEPTED} if label_names is None else set(label_names)
        self.label_ops: list[tuple[str, str, int, str]] = []
        self.comments: list[tuple[str, int, str]] = []
        self.body_edits: list[tuple[str, int, str]] = []
        # Number of leading ``edit_issue_body`` calls that raise before one
        # succeeds; ``-1`` means every call raises (a persistent gh outage).
        self.edit_failures = edit_failures
        self.edit_attempts = 0

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        return {
            "number": number,
            "title": self.title,
            "body": self.body,
            "labels": [{"name": n} for n in sorted(self.labels)],
            "state": "OPEN",
        }

    def add_label(self, repo: str, issue_number: int, label: str) -> None:
        self.labels.add(label)
        self.label_ops.append(("add", repo, issue_number, label))

    def remove_label(self, repo: str, issue_number: int, label: str) -> None:
        self.labels.discard(label)
        self.label_ops.append(("remove", repo, issue_number, label))

    def comment(self, repo: str, issue_number: int, body: str) -> None:
        self.comments.append((repo, issue_number, body))

    def edit_issue_body(self, repo: str, issue_number: int, body: str) -> None:
        # Optionally simulate a (transient or persistent) gh outage: the first
        # ``edit_failures`` calls raise; ``-1`` raises on every call.
        self.edit_attempts += 1
        if self.edit_failures == -1 or self.edit_attempts <= self.edit_failures:
            raise RuntimeError("simulated gh edit_issue_body failure")
        # Mutate the in-memory body so a re-read (this or the next gate call)
        # sees the enriched spec -- the realistic ``gh issue edit --body`` shape.
        self.body = body
        self.body_edits.append((repo, issue_number, body))


def _adds(gh: FakeGh) -> list[str]:
    return [op[3] for op in gh.label_ops if op[0] == "add"]


def _removes(gh: FakeGh) -> list[str]:
    return [op[3] for op in gh.label_ops if op[0] == "remove"]


# --------------------------------------------------------------------- #
# Escalation: INTRACTABLE / BLOCKED / ENRICHABLE -> needs-human.
# --------------------------------------------------------------------- #


def test_escalates_intractable_to_needs_human(tmp_path: Path) -> None:
    gh = FakeGh(11, "UI page", _INTRACTABLE_SPEC)
    with State(tmp_path / "state.db") as state:
        result = run_readiness_gate(gh, state, "target/repo", 11)

        assert result.outcome == "escalated"
        assert result.bucket == "INTRACTABLE"
        # Label swap: added needs-human, removed accepted.
        assert labels.NEEDS_HUMAN in _adds(gh)
        assert labels.ACCEPTED in _removes(gh)
        assert labels.ACCEPTED not in gh.labels
        # A reasoned verdict comment was posted.
        assert len(gh.comments) == 1
        assert "needs-human" in gh.comments[0][2]
        # Both label transitions were recorded, attributed to the gate.
        rows = state.list_label_transitions(11)
        recorded = {(r["op"], r["label"], r["role"]) for r in rows}
        assert ("add", labels.NEEDS_HUMAN, "readiness") in recorded
        assert ("remove", labels.ACCEPTED, "readiness") in recorded
        # Forensics: a verdict row IS recorded so the escalation is attributable
        # -- but only AFTER the swap. The row exists AND the issue is no longer
        # accepted (it is now needs-human), so the picker never re-admits it.
        row = state.get_readiness_verdict(11)
        assert row is not None
        assert row["bucket"] == "INTRACTABLE"
        assert labels.NEEDS_HUMAN in gh.labels
        assert labels.ACCEPTED not in gh.labels


def test_escalates_blocked_to_needs_human(tmp_path: Path) -> None:
    gh = FakeGh(12, "identity test", _BLOCKED_SPEC)
    with State(tmp_path / "state.db") as state:
        result = run_readiness_gate(gh, state, "target/repo", 12)
        assert result.outcome == "escalated"
        assert result.bucket == "BLOCKED"
        assert labels.NEEDS_HUMAN in _adds(gh)
        assert labels.ACCEPTED in _removes(gh)
        # Forensic verdict row recorded post-swap (issue no longer accepted).
        row = state.get_readiness_verdict(12)
        assert row is not None
        assert row["bucket"] == "BLOCKED"
        assert labels.NEEDS_HUMAN in gh.labels
        assert labels.ACCEPTED not in gh.labels


def test_escalate_records_verdict_only_after_accepted_removed(tmp_path: Path) -> None:
    """Invariant: the escalate verdict row is recorded ONLY once the issue has
    left ``factory:accepted``. If the accepted-remove fails, the issue may still
    be accepted -- a row then would re-admit gate-rejected work -- so NO verdict
    is recorded, preserving the pre-fix idempotency rationale.
    """

    class _RemoveFailsGh(FakeGh):
        def remove_label(self, repo: str, issue_number: int, label: str) -> None:
            if label == labels.ACCEPTED:
                raise RuntimeError("simulated gh remove-accepted failure")
            super().remove_label(repo, issue_number, label)

    gh = _RemoveFailsGh(31, "UI page", _INTRACTABLE_SPEC)
    with State(tmp_path / "state.db") as state:
        result = run_readiness_gate(gh, state, "target/repo", 31)
        assert result.outcome == "escalated"
        # needs-human landed, but the accepted-remove failed, so the issue still
        # carries factory:accepted.
        assert labels.NEEDS_HUMAN in gh.labels
        assert labels.ACCEPTED in gh.labels
        # No verdict may exist while the issue is still accepted.
        assert state.get_readiness_verdict(31) is None


# --------------------------------------------------------------------- #
# Enrichment: ENRICHABLE (Step 4) -> auto-enrich + re-admit.
# --------------------------------------------------------------------- #


def test_enrichable_appends_enrichment_and_stays_accepted(tmp_path: Path) -> None:
    """ENRICHABLE (guard passes): the gate appends the enrichment clause to the
    body and posts a provenance comment (with the stable marker), KEEPING the
    issue ``factory:accepted`` the entire time -- NO transient label is applied
    (crash-safety: a tick that dies mid-enrichment must leave a live-pool label).
    It records the loop-prevention enrichment marker and records NO admit verdict.
    """
    original_body = _ENRICHABLE_SPEC
    gh = FakeGh(13, "subtract helper", original_body)
    with State(tmp_path / "state.db") as state:
        result = run_readiness_gate(gh, state, "target/repo", 13)

        assert result.outcome == "enriched"
        assert result.bucket == "ENRICHABLE"

        # The body was rewritten in place: original + the enrichment clause.
        assert len(gh.body_edits) == 1
        new_body = gh.body_edits[0][2]
        assert new_body.startswith(original_body)
        assert ENRICHMENT_STRICT_MYPY in new_body
        assert gh.body == new_body  # the in-memory issue reflects the edit

        # A provenance comment carrying the stable marker + the clause was posted.
        assert len(gh.comments) == 1
        prov = gh.comments[0][2]
        assert _ENRICHMENT_MARKER in prov
        assert ENRICHMENT_STRICT_MYPY in prov

        # Crash-safety: the issue NEVER left factory:accepted. No label op at all
        # ran (no accepted-remove, no refining swap), so ACCEPTED is never absent
        # at any point -- a mid-enrichment crash self-heals via the next re-gate.
        assert gh.label_ops == []
        assert labels.ACCEPTED in gh.labels
        assert labels.REFINING not in gh.labels
        assert labels.NEEDS_HUMAN not in gh.labels  # NOT escalated
        # No label transitions were recorded either (the gate applied none).
        assert state.list_label_transitions(13) == []

        # The loop-prevention marker is recorded; NO admit verdict (the enriched
        # body re-judges TRACTABLE next tick, which is where the verdict lands).
        enrichment = state.get_readiness_enrichment(13)
        assert enrichment is not None
        assert enrichment["enrichment"] == ENRICHMENT_STRICT_MYPY
        assert state.get_readiness_verdict(13) is None


def test_enrichment_flips_reclassification_to_tractable(tmp_path: Path) -> None:
    """The convergence mechanism (unit-level): the enriched body, re-judged by a
    SECOND gate call, now classifies TRACTABLE and admits -- no second enrich.
    """
    gh = FakeGh(14, "subtract helper", _ENRICHABLE_SPEC)
    with State(tmp_path / "state.db") as state:
        first = run_readiness_gate(gh, state, "target/repo", 14)
        assert first.outcome == "enriched"

        # Second call re-reads the now-enriched body -> TRACTABLE -> admit.
        second = run_readiness_gate(gh, state, "target/repo", 14)
        assert second.outcome == "admitted"
        assert second.bucket == "TRACTABLE"
        # No further body edit and only the one provenance comment from enrich.
        assert len(gh.body_edits) == 1
        assert len(gh.comments) == 1
        # The admit verdict is now recorded, keyed by the enriched spec-hash.
        verdict = state.get_readiness_verdict(14)
        assert verdict is not None
        assert verdict["bucket"] == "TRACTABLE"


# --------------------------------------------------------------------- #
# Scope-narrowing guard: _enrichment_is_safe is additive-only + no protected file.
# --------------------------------------------------------------------- #


def test_enrichment_is_safe_rejects_non_additive() -> None:
    """(a) A new_body that removes/alters an existing spec line is NOT additive
    (old_body is not a prefix of new_body) -> rejected.
    """
    old_body = "line1\nline2\nline3"
    non_additive = "line1\nline3"  # line2 dropped
    assert _enrichment_is_safe(old_body, non_additive) is False


def test_enrichment_is_safe_rejects_protected_file_reference() -> None:
    """(b) An additive new_body whose appended delta references a
    policy.PROTECTED_FILES path (or a protected prefix) is rejected.
    """
    old_body = "Implement subtract in ops.py."
    # Additive (starts with old_body) but the delta touches a protected file.
    assert _enrichment_is_safe(old_body, old_body + "\n\nAlso edit FACTORY_RULES.md.") is False
    # Every protected filename + prefix is caught by the delta scan.
    for name in policy.PROTECTED_FILES:
        assert _enrichment_is_safe(old_body, f"{old_body}\n\ntouch {name}") is False
    for prefix in policy.PROTECTED_PREFIXES:
        delta = f"{old_body}\n\nedit {prefix}workflows/ci.yml"
        assert _enrichment_is_safe(old_body, delta) is False


def test_enrichment_is_safe_accepts_real_template() -> None:
    """(c) The real strict-mypy template (additive, no protected file) -> True."""
    old_body = "Implement subtract(a, b) in ops.py."
    new_body = old_body + "\n\n" + ENRICHMENT_STRICT_MYPY
    assert _enrichment_is_safe(old_body, new_body) is True


def test_original_body_naming_protected_file_is_not_falsely_rejected() -> None:
    """Only the appended DELTA is scanned: a spec whose ORIGINAL body legitimately
    names a protected file is still enrichable (the guard does not false-reject).
    """
    old_body = "Do NOT touch FACTORY_RULES.md; add subtract to ops.py."
    new_body = old_body + "\n\n" + ENRICHMENT_STRICT_MYPY
    assert _enrichment_is_safe(old_body, new_body) is True


def test_gate_escalates_when_scope_guard_rejects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gate-level: when the scope guard rejects the enrichment (here a judge that
    emits a protected-file-referencing enrichment), the gate does NOT enrich --
    it escalates to needs-human and leaves the body unchanged.
    """

    class _ProtectedEnrichJudge:
        def classify(self, spec_text: str) -> ReadinessVerdict:
            return ReadinessVerdict(
                bucket="ENRICHABLE",
                confidence=1.0,
                reasoning="gap",
                enrichment="Annotate everything and also edit FACTORY_RULES.md.",
            )

    monkeypatch.setattr(gate_module, "DeterministicReadinessJudge", _ProtectedEnrichJudge)

    gh = FakeGh(15, "subtract helper", _ENRICHABLE_SPEC)
    with State(tmp_path / "state.db") as state:
        result = run_readiness_gate(gh, state, "target/repo", 15)

        assert result.outcome == "escalated"
        assert result.bucket == "ENRICHABLE"
        # NOT enriched: body untouched, no enrichment marker recorded.
        assert gh.body_edits == []
        assert state.get_readiness_enrichment(15) is None
        # Escalated to needs-human with a scope-guard-reject explanation.
        assert labels.NEEDS_HUMAN in _adds(gh)
        assert labels.ACCEPTED in _removes(gh)
        assert "scope-narrowing" in gh.comments[0][2].lower()


# --------------------------------------------------------------------- #
# Loop prevention: already-enriched + still ENRICHABLE -> escalate.
# --------------------------------------------------------------------- #


def test_already_enriched_still_enrichable_escalates(tmp_path: Path) -> None:
    """An issue already enriched once (a persisted enrichment marker) that is
    STILL ENRICHABLE escalates to needs-human instead of re-enriching -- the
    infinite-edit-loop break.
    """
    gh = FakeGh(16, "subtract helper", _ENRICHABLE_SPEC)
    with State(tmp_path / "state.db") as state:
        # Simulate a prior enrichment that did NOT flip the verdict.
        digest = spec_hash(spec_text_from_issue(gh.get_issue("target/repo", 16)))
        state.record_readiness_enrichment(16, digest, ENRICHMENT_STRICT_MYPY)

        result = run_readiness_gate(gh, state, "target/repo", 16)

        assert result.outcome == "escalated"
        assert result.bucket == "ENRICHABLE"
        # No SECOND body edit -- the loop guard fired before any enrichment.
        assert gh.body_edits == []
        # Escalated to needs-human with a loop-break explanation.
        assert labels.NEEDS_HUMAN in _adds(gh)
        assert labels.ACCEPTED in _removes(gh)
        assert "already" in gh.comments[0][2].lower()


# --------------------------------------------------------------------- #
# Edit-failure path: a body edit that raises (FIX 2 + FIX 4).
# --------------------------------------------------------------------- #


def test_single_edit_failure_retries_next_tick(tmp_path: Path) -> None:
    """A SINGLE transient ``edit_issue_body`` failure records NO success marker,
    posts NO provenance comment, leaves the body unchanged, and keeps the issue
    ``factory:accepted`` -- so it simply retries on the next tick.
    """
    gh = FakeGh(50, "subtract helper", _ENRICHABLE_SPEC, edit_failures=1)
    with State(tmp_path / "state.db") as state:
        result = run_readiness_gate(gh, state, "target/repo", 50)

        assert result.outcome == "enriched"  # the enrichment branch was taken
        # The edit was attempted but raised: body unchanged, no success recorded.
        assert gh.edit_attempts == 1
        assert gh.body_edits == []
        assert gh.body == _ENRICHABLE_SPEC
        # No provenance comment on a failed edit (co-located with the marker) --
        # this is the anti-spam property.
        assert gh.comments == []
        assert state.get_readiness_enrichment(50) is None
        # Crash-safe: the issue never left factory:accepted, never escalated.
        assert gh.label_ops == []
        assert labels.ACCEPTED in gh.labels
        assert labels.NEEDS_HUMAN not in gh.labels
        # The attempt WAS counted (bounds the retry loop) even though it failed.
        assert (
            state.get_readiness_enrichment_attempts(
                50, spec_hash(spec_text_from_issue(gh.get_issue("target/repo", 50)))
            )
            == 1
        )


def test_repeated_edit_failures_escalate_at_cap_without_comment_spam(tmp_path: Path) -> None:
    """A PERSISTENT ``edit_issue_body`` failure escalates to needs-human after
    :data:`_ENRICHMENT_ATTEMPT_CAP` attempts (the livelock escape hatch), and
    posts NO provenance comment on any of the failed ticks -- so the total
    comment count is bounded (exactly the ONE escalation comment), not one per
    tick forever.
    """
    gh = FakeGh(51, "subtract helper", _ENRICHABLE_SPEC, edit_failures=-1)  # always fails
    with State(tmp_path / "state.db") as state:
        # The first _ENRICHMENT_ATTEMPT_CAP ticks each attempt + fail the edit,
        # stay accepted, and post no comment.
        for _tick in range(_ENRICHMENT_ATTEMPT_CAP):
            result = run_readiness_gate(gh, state, "target/repo", 51)
            assert result.outcome == "enriched"
            assert gh.comments == []  # NO provenance-comment spam
            assert gh.body_edits == []  # every edit raised
            assert labels.ACCEPTED in gh.labels  # stays in the live pool
            assert labels.NEEDS_HUMAN not in gh.labels

        assert gh.edit_attempts == _ENRICHMENT_ATTEMPT_CAP

        # The next tick sees prior_attempts == cap -> escalate to needs-human.
        final = run_readiness_gate(gh, state, "target/repo", 51)
        assert final.outcome == "escalated"
        assert final.bucket == "ENRICHABLE"
        # No further edit attempt on the escalating tick.
        assert gh.edit_attempts == _ENRICHMENT_ATTEMPT_CAP
        assert labels.NEEDS_HUMAN in _adds(gh)
        assert labels.ACCEPTED in _removes(gh)
        # Comment count is BOUNDED: exactly one (the escalation), never per-tick.
        assert len(gh.comments) == 1
        assert "failed to apply" in gh.comments[0][2].lower()
        assert str(_ENRICHMENT_ATTEMPT_CAP) in gh.comments[0][2]


# --------------------------------------------------------------------- #
# Admission: TRACTABLE stays accepted + records the verdict.
# --------------------------------------------------------------------- #


def test_admits_tractable_leaves_accepted_and_records_verdict(tmp_path: Path) -> None:
    gh = FakeGh(20, "subtract", _TRACTABLE_SPEC)
    with State(tmp_path / "state.db") as state:
        result = run_readiness_gate(gh, state, "target/repo", 20)

        assert result.outcome == "admitted"
        assert result.bucket == "TRACTABLE"
        # No label ops: the issue stays factory:accepted for the coder.
        assert gh.label_ops == []
        assert labels.ACCEPTED in gh.labels
        assert gh.comments == []
        # The verdict is recorded, keyed by the CURRENT spec-hash, so the
        # picker won't re-gate this spec.
        row = state.get_readiness_verdict(20)
        assert row is not None
        assert row["bucket"] == "TRACTABLE"
        expected_hash = spec_hash(spec_text_from_issue(gh.get_issue("target/repo", 20)))
        assert row["spec_hash"] == expected_hash


# --------------------------------------------------------------------- #
# Idempotency.
# --------------------------------------------------------------------- #


def test_second_call_on_escalated_issue_is_noop(tmp_path: Path) -> None:
    """A second gate call on an issue the first call escalated is a no-op:
    it does not re-escalate or re-comment (the needs-human short-circuit).
    """
    gh = FakeGh(11, "UI page", _INTRACTABLE_SPEC)
    with State(tmp_path / "state.db") as state:
        run_readiness_gate(gh, state, "target/repo", 11)  # escalates
        ops_after_first = list(gh.label_ops)
        assert len(gh.comments) == 1

        # gh now reports needs-human (accepted already removed).
        result2 = run_readiness_gate(gh, state, "target/repo", 11)
        assert result2.outcome == "already-escalated"
        assert result2.bucket is None
        # No new label ops, no second comment.
        assert gh.label_ops == ops_after_first
        assert len(gh.comments) == 1


def test_already_escalated_reconciles_leftover_accepted(tmp_path: Path) -> None:
    """An issue carrying BOTH needs-human and accepted (a prior escalation
    whose accepted-remove failed) gets accepted dropped -- reconcile, not just
    skip -- so the picker stops re-selecting it.
    """
    gh = FakeGh(
        30,
        "UI page",
        _INTRACTABLE_SPEC,
        label_names={labels.ACCEPTED, labels.NEEDS_HUMAN},
    )
    with State(tmp_path / "state.db") as state:
        result = run_readiness_gate(gh, state, "target/repo", 30)
        assert result.outcome == "already-escalated"
        # Accepted was reconciled away; needs-human stays.
        assert labels.ACCEPTED in _removes(gh)
        assert labels.ACCEPTED not in gh.labels
        assert labels.NEEDS_HUMAN in gh.labels
        # No re-comment (already escalated).
        assert gh.comments == []
        # The reconcile transition was recorded.
        rows = state.list_label_transitions(30)
        assert ("remove", labels.ACCEPTED, "readiness") in {
            (r["op"], r["label"], r["role"]) for r in rows
        }


def test_tractable_second_call_does_not_escalate(tmp_path: Path) -> None:
    """A second gate call on a TRACTABLE issue still admits (never escalates);
    the picker-level idempotency (no re-gate) is covered in the orchestrator
    integration test.
    """
    gh = FakeGh(20, "subtract", _TRACTABLE_SPEC)
    with State(tmp_path / "state.db") as state:
        run_readiness_gate(gh, state, "target/repo", 20)
        result2 = run_readiness_gate(gh, state, "target/repo", 20)
        assert result2.outcome == "admitted"
        assert gh.label_ops == []  # never escalated
        assert gh.comments == []


# --------------------------------------------------------------------- #
# HOLDOUT: the gate's only input is the issue spec (title + body).
# --------------------------------------------------------------------- #

# Coder artifacts the gate must NEVER read.
_FORBIDDEN_FIELDS = {
    "diff": "def sneaky(): pass",
    "coder_transcript": "the coder said streamlit somewhere",
    "run_dir": "runs/01ABC/coder_stdout.txt",
    "pr_description": "This PR builds a Streamlit dashboard",
    "role_stdout": "Streamlit app.py",
    "commit_message": "depends on ui, not yet merged",
}


def test_spec_text_reads_only_title_and_body() -> None:
    """``spec_text_from_issue`` extracts EXACTLY title + body -- no coder
    artifact leaks into the classified spec, even when present on the dict.
    """
    issue: dict[str, Any] = {
        "number": 1,
        "title": "Implement subtract(a: int, b: int) -> int",
        "body": "Add subtract to ops.py.",
        "labels": [{"name": labels.ACCEPTED}],
        **_FORBIDDEN_FIELDS,
    }
    spec = spec_text_from_issue(issue)
    assert spec == "Implement subtract(a: int, b: int) -> int\nAdd subtract to ops.py."
    for value in _FORBIDDEN_FIELDS.values():
        assert value not in spec


def test_gate_verdict_disjoint_from_coder_artifacts(tmp_path: Path) -> None:
    """The classified bucket depends ONLY on the spec: injecting a coder
    transcript / diff / run-dir that MENTIONS 'streamlit' does not flip a
    TRACTABLE spec to INTRACTABLE, because those fields are never read.
    """
    body = _TRACTABLE_SPEC
    gh = FakeGh(40, "subtract", body)
    # Poison the issue dict with a streamlit-mentioning coder artifact; the
    # gate must ignore it (it reads only title + body).
    original_get_issue = gh.get_issue

    def poisoned_get_issue(repo: str, number: int) -> dict[str, Any]:
        issue = original_get_issue(repo, number)
        issue.update(_FORBIDDEN_FIELDS)  # coder_transcript mentions streamlit
        return issue

    gh.get_issue = poisoned_get_issue  # type: ignore[method-assign]
    with State(tmp_path / "state.db") as state:
        result = run_readiness_gate(gh, state, "target/repo", 40)
        # Still TRACTABLE: the streamlit-mentioning artifacts were not read.
        assert result.outcome == "admitted"
        assert result.bucket == "TRACTABLE"


def test_run_readiness_gate_signature_excludes_coder_artifacts() -> None:
    """Structural holdout guard: ``run_readiness_gate`` accepts no
    coder-artifact parameter (mirrors ``tests/test_holdout.py``).
    """
    params = set(inspect.signature(run_readiness_gate).parameters)
    assert params == {"gh", "state", "target_repo", "issue_number"}
    forbidden = {"diff", "transcript", "run_dir", "pr_description", "coder_transcript"}
    assert not (forbidden & params)
