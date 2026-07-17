"""The feasibility-reject intake gate (Phase RG Steps 3-4).

A NEW intake stage between triage-ACCEPT and the coder's implement. The
orchestrator picker (:func:`void_furnace.orchestrator._pick_next_action`)
routes each ``factory:accepted`` issue that has NOT yet been judged for its
current spec through :func:`run_readiness_gate`; the gate runs the deterministic
readiness judge (Phase RG Step 2) over the issue SPEC and dispatches on the
verdict bucket:

- **admits** TRACTABLE (leaves ``factory:accepted``, records a TRACTABLE verdict
  so the coder proceeds on a later tick and the gate does not re-run), or
- **enriches** ENRICHABLE (Phase RG Step 4): rewrites the issue body in-place by
  APPENDING the judge's deterministic ``enrichment`` clause (the strict-mypy
  annotation requirement -- a fixed TEMPLATE, no LLM), then posts a provenance
  comment. The issue **stays ``factory:accepted`` the entire time** -- the
  deterministic single-tick enrichment applies NO transient label (see the
  crash-safety note below). Because the enriched body now states the annotation
  clause, the NEXT tick re-judges it TRACTABLE and admits -- the intended
  accepted -> (enriched, still accepted) -> implement convergence, or
- **escalates** INTRACTABLE / BLOCKED (swaps ``factory:accepted`` ->
  ``factory:needs-human``, records both label transitions, posts a reasoned
  verdict comment), so the open coder never burns implement attempts on work it
  cannot do.

The enrichment path is guarded three ways, each falling back to a human
escalation (the safe direction): a deterministic **scope-narrowing guard**
(:func:`_enrichment_is_safe` -- the enrichment must be additive-only and
reference no protected file); a **loop guard** (a persisted
``readiness_enrichments`` success marker) that escalates an issue already
enriched once yet STILL ENRICHABLE rather than re-enriching forever; and an
**attempt cap** (:data:`_ENRICHMENT_ATTEMPT_CAP`, backed by
``readiness_enrichment_attempts``) that escalates an issue whose body edit has
FAILED to apply that many times -- so a persistent ``gh.edit_issue_body`` outage
escalates instead of retrying + re-commenting every tick forever (the
validator-#188-class livelock).

**Crash-safety (why the issue never leaves ``factory:accepted``).** A tick can
die mid-enrichment (WSL2 idle-shutdown #32 / systemd 255 -- documented substrate
realities). If the path swapped the label to a transient ``factory:refining`` and
died before swapping back, nothing (no picker branch, no recovery case) would
re-select a refining-only issue -- it would orphan forever. So the enrichment
path keeps ``factory:accepted`` throughout and applies NO transient label: a
crash mid-enrichment leaves the issue ``factory:accepted`` -> re-gated next tick
-> self-healing (re-enrich if the body edit had not landed; admit via the normal
TRACTABLE convergence if it had). This mirrors why :func:`_escalate` is
crash-safe. ``factory:refining`` stays defined in the label vocabulary as
reserved -- the deterministic enrichment simply does not need a transient state.

**Feature flag (ships DARK).** The gate is gated behind the operator env flag
``VF_READINESS_GATE`` (default OFF -- see :func:`readiness_gate_enabled`). While
OFF, the orchestrator picker skips the readiness branch entirely and an
accepted issue goes straight to ``implement`` (the exact pre-RG3 behavior), so
the gate never runs (and enrichment never runs). This lets the phase land INERT
in production until the operator turns it ON for the soak.

Two load-bearing non-goals:

- **ZERO model calls / ZERO OAuth.** The gate reuses the deterministic
  :class:`~void_furnace.readiness.DeterministicReadinessJudge`, which makes no
  model call; the gate itself dispatches no coder and spawns no subprocess. It
  is a pure label + DB + comment transition. This gate is 100% deterministic.
- **HOLDOUT.** The gate's ONLY input is the issue spec (title + body) --
  exactly the boundary triage and the critic respect. It never reads coder
  transcripts, run directories, or role stdout. :func:`spec_text_from_issue`
  is the single point where the spec is extracted, and it reads only
  ``title`` + ``body``.
"""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from types import ModuleType
from typing import Any, Final, Literal

from void_furnace import labels, policy
from void_furnace.readiness import (
    DeterministicReadinessJudge,
    ReadinessBucket,
    ReadinessVerdict,
)
from void_furnace.state import State

logger = logging.getLogger(__name__)

# Role tag stamped on every label transition this gate records, so the UI /
# audit trail attributes intake escalations to the readiness gate (not triage
# / recovery / coder). Mirrors recovery's ``role="recovery"`` convention.
_ROLE: Final[str] = "readiness"

# Buckets the gate escalates to needs-human. As of Step 4, ENRICHABLE is NO
# LONGER here -- it routes through the automated enrichment + re-admit path
# (:func:`_enrich`) instead, escalating only when a guard rejects. TRACTABLE is
# the only admit bucket. Typed ``frozenset[str]`` (not
# ``frozenset[ReadinessBucket]``) so the set-literal's inferred element type
# does not fight the Literal alias; membership of a ``ReadinessBucket`` (a str
# subtype) is unaffected.
_ESCALATE_BUCKETS: Final[frozenset[str]] = frozenset({"INTRACTABLE", "BLOCKED"})

# Separator inserted between the original spec body and the appended enrichment
# clause. A blank line keeps the enrichment a clearly-fenced trailing section of
# the rewritten body (and makes the additive-only guard's prefix check exact).
_ENRICHMENT_SEPARATOR: Final[str] = "\n\n"

# How many times the gate may attempt to apply an enrichment for the SAME spec
# (issue, spec_hash) before it gives up and escalates to needs-human. A failed
# ``gh.edit_issue_body`` leaves the body (hence spec_hash) unchanged, so each
# retry lands on the same ``readiness_enrichment_attempts`` key; once the prior
# count reaches this cap, the gate escalates ("enrichment failed to apply after N
# attempts") rather than retrying + re-commenting forever. A single transient
# failure still just retries next tick -- only repeated failure escalates. Mirrors
# recovery's ``FIX_BUDGET`` bound (a small integer cap that flips to needs-human).
_ENRICHMENT_ATTEMPT_CAP: Final[int] = 3

# Stable HTML-comment marker embedded in the provenance comment the gate posts
# on an enriched issue. A namespaced ``factory:`` marker (NOT a lifecycle label)
# so the operator trail is greppable; kept out of ``labels.ALL_LABELS`` and thus
# defined via ``labels.LABEL_PREFIX`` to satisfy the ``test_labels.py`` AST
# guard forbidding raw ``factory:`` literals outside ``labels.py``.
_ENRICHMENT_MARKER: Final[str] = f"<!-- {labels.LABEL_PREFIX}readiness-enriched -->"

# Operator feature flag: the gate ships DARK behind this env var (default OFF).
# Truthy (``1`` / ``true`` / ``yes`` / ``on``, case-insensitive, whitespace-
# stripped) = ON; unset / empty / anything else = OFF. Matches the direct
# ``os.environ.get`` env-flag idiom used elsewhere in the factory (e.g.
# ``VOID_FURNACE_RETRO_AUTO`` in :mod:`void_furnace.main`).
_READINESS_GATE_ENV: Final[str] = "VF_READINESS_GATE"
_TRUTHY: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})


def readiness_gate_enabled() -> bool:
    """Return True iff the operator has turned the readiness gate ON.

    Reads the ``VF_READINESS_GATE`` env flag (default OFF). When OFF, the
    orchestrator picker's readiness branch is skipped entirely and an accepted
    issue goes straight to ``implement`` -- the exact pre-RG3 behavior -- so the
    gate never runs; the gate ships INERT until the operator flips this ON for
    the soak. When ON, unjudged accepted issues route through the gate.
    """
    return os.environ.get(_READINESS_GATE_ENV, "").strip().lower() in _TRUTHY


#: What a single :func:`run_readiness_gate` call did.
#:
#: - ``"admitted"``          -- TRACTABLE: left ``factory:accepted``, recorded
#:   the verdict so the picker dispatches the coder next tick.
#: - ``"enriched"``          -- ENRICHABLE (Step 4): the gate took the enrichment
#:   branch this tick. On a successful body edit it appended the deterministic
#:   enrichment clause + posted a provenance comment, leaving the issue
#:   ``factory:accepted`` (no transient label) so the coder builds the enriched
#:   spec (re-judged TRACTABLE) next tick. On a transient body-edit failure it
#:   recorded the attempt and posted NO comment (retries next tick, bounded by
#:   :data:`_ENRICHMENT_ATTEMPT_CAP`); the issue stays ``factory:accepted``.
#: - ``"escalated"``         -- INTRACTABLE / BLOCKED (or ENRICHABLE rejected by
#:   the scope guard, the loop guard, or the attempt cap): swapped to
#:   ``factory:needs-human`` + posted a verdict comment.
#: - ``"already-escalated"`` -- the issue already carried ``factory:needs-human``
#:   on entry; the gate reconciled (dropped a leftover ``factory:accepted``) and
#:   made no other change.
ReadinessGateOutcome = Literal["admitted", "enriched", "escalated", "already-escalated"]


@dataclass(frozen=True)
class ReadinessGateResult:
    """The outcome of one :func:`run_readiness_gate` call.

    Attributes:
        issue_number: The issue the gate ran over.
        spec_hash: The stable hash of the spec the gate judged (the picker's
            idempotency key -- a re-edited spec yields a different hash).
        outcome: One of :data:`ReadinessGateOutcome`.
        bucket: The judge's bucket, or ``None`` for the ``already-escalated``
            short-circuit (which does not re-classify).
        reasoning: The judge's one-sentence rationale, or a short note for the
            ``already-escalated`` short-circuit.
    """

    issue_number: int
    spec_hash: str
    outcome: ReadinessGateOutcome
    bucket: ReadinessBucket | None
    reasoning: str


def spec_text_from_issue(issue: Mapping[str, Any]) -> str:
    """Return the readiness gate's ONLY input: the issue spec (title + body).

    HOLDOUT boundary: this is the single point where the spec text is
    extracted, and it reads exactly two author-written fields -- ``title`` and
    ``body`` -- and nothing else. No coder transcript, run-dir, or role stdout
    is ever in scope. Mirrors the validator's holdout-safe scope join
    (``f"{issue_title or ''}\\n{issue_body}"``) so the readiness classifier
    sees the same spec text the critic's scope pre-flight does.

    A missing / falsy ``title`` or ``body`` degrades to an empty string (the
    stub-issue shape ``{"number": N, "labels": []}`` yields ``"\\n"``).
    """
    title = issue.get("title") or ""
    body = issue.get("body") or ""
    return f"{title}\n{body}"


def spec_hash(spec_text: str) -> str:
    """Stable SHA-256 hex digest of ``spec_text`` (the picker's idempotency key).

    Mirrors the ``hashlib.sha256(...).hexdigest()`` convention used for the
    governance-SHA fingerprint in :mod:`void_furnace.main`. The producer (the
    picker, hashing the ``list_issues_by_label`` dict) and the consumer (this
    gate, hashing the ``get_issue`` dict) both route through
    :func:`spec_text_from_issue` + this function, so they agree on the hash for
    the same spec -- a re-edited spec re-judges, an unchanged one does not.
    """
    return hashlib.sha256(spec_text.encode("utf-8")).hexdigest()


def _issue_label_names(issue: Mapping[str, Any]) -> set[str]:
    """Return the set of label names on ``issue``.

    Local copy of the orchestrator's flattener (importing it would cycle:
    orchestrator imports this module). ``gh issue view --json labels`` returns
    each label as a dict (``{"name": ...}``) or, on stub paths, a bare string;
    both flatten to a name here.
    """
    out: set[str] = set()
    raw = issue.get("labels") or []
    if not isinstance(raw, list):
        return out
    for lbl in raw:
        if isinstance(lbl, dict):
            name = lbl.get("name")
            if isinstance(name, str):
                out.add(name)
        elif isinstance(lbl, str):
            out.add(lbl)
    return out


def _escalation_comment(verdict: ReadinessVerdict) -> str:
    """Build the reasoned verdict comment posted on an escalated issue.

    Used for the INTRACTABLE / BLOCKED buckets. ENRICHABLE no longer escalates
    via this comment on the default path (it enriches instead); the ENRICHABLE
    guard-rejection fallbacks (:func:`_scope_guard_reject_comment` /
    :func:`_enrichment_loop_comment`) pass their own comment bodies.
    """
    return "\n".join(
        [
            "**Readiness gate: escalated to needs-human**",
            "",
            f"Bucket: `{verdict.bucket}`",
            f"Reason: {verdict.reasoning}",
        ]
    )


def _escalate(
    gh: ModuleType,
    state: State,
    target_repo: str,
    issue_number: int,
    verdict: ReadinessVerdict,
    *,
    comment_body: str | None = None,
) -> bool:
    """Post the reasoned comment, then swap ``factory:accepted`` -> ``needs-human``.

    Returns ``True`` iff the ``factory:accepted`` removal SUCCEEDED (the issue is
    now no longer accepted). The main INTRACTABLE / BLOCKED caller uses this to
    record a forensic ``readiness_verdicts`` row ONLY once the swap has taken the
    issue out of the picker's accepted pool -- a row recorded while the issue was
    still accepted would re-admit gate-rejected work (see ``run_readiness_gate``).
    ``False`` means the accepted-remove failed and the issue may still be
    accepted, so the caller records nothing (the already-escalated reconcile
    drops the leftover accepted next tick).

    Ordering + wrapping mirror the triage workflow's proven pattern
    (:mod:`void_furnace.workflows.triage`): post the operator-facing comment
    FIRST so the reasoned trail exists even if a later label call fails, and
    wrap EVERY gh call (comment, add_label, remove_label) in try/except that
    logs and continues rather than propagating. The orchestrator's readiness
    dispatch branch only catches ``SubprocessUnkillable``, so an unwrapped gh
    hiccup here would crash the whole tick AND (because the next tick's
    already-escalated short-circuit re-comments nothing) permanently lose the
    comment -- both are avoided by posting the comment before any label change
    and never letting a gh error escape.

    Label ordering within the swap: add needs-human BEFORE removing accepted so
    the human-attention marker lands even if the accepted-remove fails; a
    leftover ``factory:accepted`` self-heals next tick via the needs-human
    short-circuit's reconcile. Mirrors recovery.case3's ordering. Each
    label-transition record is written ONLY AFTER its paired gh op succeeds
    (``record_label_transition``'s contract) -- enforced via the try/else.

    ``comment_body`` overrides the default :func:`_escalation_comment` body --
    the ENRICHABLE guard-rejection paths pass a reason-specific explanation
    (scope guard rejected / already-enriched loop break).
    """
    body = comment_body if comment_body is not None else _escalation_comment(verdict)
    # 1. Comment FIRST so the reasoned operator trail survives a later
    #    label-call failure (mirrors triage's "post comment before labels").
    try:
        gh.comment(target_repo, issue_number, body)
    except Exception as exc:  # noqa: BLE001 -- comment failure must not crash the tick
        logger.warning(
            "readiness.gate.comment_failed",
            extra={"issue_number": issue_number, "error": str(exc)},
        )

    # 2. Add needs-human. Record the transition only if the gh op succeeded.
    try:
        gh.add_label(target_repo, issue_number, labels.NEEDS_HUMAN)
    except Exception as exc:  # noqa: BLE001 -- label failure must not crash the tick
        logger.warning(
            "readiness.gate.add_needs_human_failed",
            extra={"issue_number": issue_number, "error": str(exc)},
        )
    else:
        state.record_label_transition(
            issue_number,
            op="add",
            label=labels.NEEDS_HUMAN,
            role=_ROLE,
            run_id=None,
        )

    # 3. Remove accepted. Record the transition only if the gh op succeeded.
    accepted_removed = False
    try:
        gh.remove_label(target_repo, issue_number, labels.ACCEPTED)
    except Exception as exc:  # noqa: BLE001 -- label failure must not crash the tick
        logger.warning(
            "readiness.gate.remove_accepted_failed",
            extra={"issue_number": issue_number, "error": str(exc)},
        )
    else:
        accepted_removed = True
        state.record_label_transition(
            issue_number,
            op="remove",
            label=labels.ACCEPTED,
            role=_ROLE,
            run_id=None,
        )
    return accepted_removed


def _reconcile_drop_accepted(
    gh: ModuleType,
    state: State,
    target_repo: str,
    issue_number: int,
) -> None:
    """Drop a leftover ``factory:accepted`` on an already-escalated issue.

    Reconcile-not-just-skip: an issue that already carries needs-human but
    still has accepted (a prior escalation whose accepted-remove failed) would
    otherwise re-enter the gate forever. Dropping accepted here removes it from
    the picker's accepted pool.

    Finding F3: wrap the gh call so a transient failure logs and continues
    rather than crashing the tick, and record the paired transition only AFTER
    the remove succeeds (``record_label_transition``'s contract) -- via the
    try/else.
    """
    try:
        gh.remove_label(target_repo, issue_number, labels.ACCEPTED)
    except Exception as exc:  # noqa: BLE001 -- label failure must not crash the tick
        logger.warning(
            "readiness.gate.reconcile_remove_accepted_failed",
            extra={"issue_number": issue_number, "error": str(exc)},
        )
    else:
        state.record_label_transition(
            issue_number,
            op="remove",
            label=labels.ACCEPTED,
            role=_ROLE,
            run_id=None,
        )


def _references_protected_file(text: str) -> bool:
    """True iff ``text`` mentions any :data:`policy.PROTECTED_FILES` path.

    The scope-narrowing guard uses this to refuse an enrichment that would
    smuggle a governance / CI / smoke-script edit into the spec. Checks the
    protected filenames AND the protected path prefixes (``.github/``) as plain
    substrings -- a conservative net (a false-positive here only downgrades an
    enrichment to a human escalation, the safe direction).
    """
    for name in policy.PROTECTED_FILES:
        if name in text:
            return True
    return any(prefix in text for prefix in policy.PROTECTED_PREFIXES)


def _enrichment_is_safe(old_body: str, new_body: str) -> bool:
    """The deterministic scope-narrowing guard (the G2-firewall safety net).

    A SEPARATE, independently-testable pure function that inspects the proposed
    ``(old_body, new_body)`` pair and returns True only when the edit is a safe,
    additive-only enrichment:

    1. **Additive-only.** ``new_body`` MUST be ``old_body`` with text appended --
       i.e. ``old_body`` is an exact leading prefix of ``new_body``. This means
       every existing spec line survives verbatim, in order; a ``new_body`` that
       removes, reorders, or alters any existing line (a scope-narrowing attempt)
       is NOT a prefix-extension and is rejected. The template path always builds
       ``new_body = old_body + separator + enrichment`` so this always holds in
       practice; the guard is the firewall that would catch a future non-additive
       enrichment strategy.
    2. **No protected-file reference.** The APPENDED delta
       (``new_body[len(old_body):]``) MUST NOT mention any
       :data:`policy.PROTECTED_FILES` path, so an enrichment can never inject a
       governance / CI edit into the spec. Only the delta is scanned (not the
       whole ``new_body``) so a spec whose ORIGINAL body legitimately names a
       protected file is not falsely rejected.

    Returns True iff BOTH hold. On False, the gate does NOT enrich -- it falls
    back to escalating to a human (the safe fallback).
    """
    if not new_body.startswith(old_body):
        return False
    added = new_body[len(old_body) :]
    return not _references_protected_file(added)


def _enrichment_provenance_comment(enrichment: str) -> str:
    """The provenance comment posted on a successfully enriched issue.

    Carries the stable :data:`_ENRICHMENT_MARKER` (operator-greppable trail of
    which issues the gate auto-enriched) plus the exact clause appended and why.
    """
    return "\n".join(
        [
            _ENRICHMENT_MARKER,
            "**Readiness gate: spec auto-enriched**",
            "",
            "This issue was ENRICHABLE -- tractable except for a fixable spec "
            "gap the open coder cannot infer. The gate appended the following "
            "clause to the issue body (a deterministic template, no model call); "
            "the issue stays `factory:accepted` and is re-judged next tick so the "
            "coder builds the enriched spec:",
            "",
            f"> {enrichment}",
        ]
    )


def _scope_guard_reject_comment(verdict: ReadinessVerdict) -> str:
    """Escalation comment when the scope-narrowing guard rejects an enrichment."""
    return "\n".join(
        [
            "**Readiness gate: escalated to needs-human**",
            "",
            f"Bucket: `{verdict.bucket}`",
            f"Reason: {verdict.reasoning}",
            "",
            "The proposed spec-enrichment was REJECTED by the scope-narrowing "
            "guard (it was non-additive or referenced a protected file), so it "
            "was NOT applied; the issue is routed to a human instead.",
        ]
    )


def _enrichment_loop_comment(verdict: ReadinessVerdict) -> str:
    """Escalation comment when an already-enriched issue is still ENRICHABLE."""
    return "\n".join(
        [
            "**Readiness gate: escalated to needs-human**",
            "",
            f"Bucket: `{verdict.bucket}`",
            f"Reason: {verdict.reasoning}",
            "",
            "This issue was already auto-enriched once and is STILL ENRICHABLE, "
            "so re-enriching would loop. It is routed to a human instead.",
        ]
    )


def _enrichment_attempt_cap_comment(verdict: ReadinessVerdict, attempts: int) -> str:
    """Escalation comment when the enrichment body edit failed to apply N times.

    The livelock escape hatch: a persistent ``gh.edit_issue_body`` failure would
    otherwise retry every tick forever. After :data:`_ENRICHMENT_ATTEMPT_CAP`
    attempts on the same spec, the gate escalates to a human instead.
    """
    return "\n".join(
        [
            "**Readiness gate: escalated to needs-human**",
            "",
            f"Bucket: `{verdict.bucket}`",
            f"Reason: {verdict.reasoning}",
            "",
            f"The spec-enrichment edit failed to apply after {attempts} attempts "
            "(the issue body could not be rewritten), so the issue is routed to a "
            "human instead of retrying indefinitely.",
        ]
    )


def _current_issue_body(
    gh: ModuleType,
    target_repo: str,
    issue_number: int,
    fallback: str,
) -> str:
    """Re-read the issue body immediately before the destructive full-body edit.

    ``gh.edit_issue_body`` replaces the WHOLE body, so computing the new body
    from a stale ``get_issue`` snapshot captured several gh calls earlier (at
    tick start) risks clobbering a concurrent change with a stale full replace.
    Re-fetching here narrows that window to a single call. Low risk under the
    single-writer factory, but cheap correctness. Best-effort: a re-fetch failure
    (or a missing ``body``) degrades to the ``fallback`` (the tick-start body)
    rather than crashing the tick.
    """
    try:
        fresh = gh.get_issue(target_repo, issue_number)
    except Exception as exc:  # noqa: BLE001 -- re-fetch failure must not crash the tick
        logger.warning(
            "readiness.gate.enrich_refetch_failed",
            extra={"issue_number": issue_number, "error": str(exc)},
        )
        return fallback
    body = fresh.get("body")
    return body if isinstance(body, str) else fallback


def _enrich(
    gh: ModuleType,
    state: State,
    target_repo: str,
    issue_number: int,
    old_body: str,
    digest: str,
    verdict: ReadinessVerdict,
) -> ReadinessGateResult:
    """Auto-enrich an ENRICHABLE issue (Phase RG Step 4), or escalate on a guard.

    The issue stays ``factory:accepted`` the ENTIRE time -- no transient label is
    applied. A tick can die mid-enrichment (WSL2 idle-shutdown #32 / systemd 255);
    keeping the live-pool label means a crash re-gates the issue next tick
    (self-healing) instead of orphaning a refining-only issue nothing re-selects.

    Three guards run first, each falling back to a human escalation (the safe
    direction):

    - **Loop guard.** If a ``readiness_enrichments`` SUCCESS marker already exists
      for this issue and it is STILL ENRICHABLE, re-enriching would loop (a prior
      successful enrichment did not flip the verdict), so escalate instead.
    - **Attempt cap.** If the body edit has already FAILED
      :data:`_ENRICHMENT_ATTEMPT_CAP` times for this exact spec (a persistent
      ``gh.edit_issue_body`` outage), escalate instead of retrying forever -- the
      livelock escape hatch. A single transient failure still just retries next
      tick.
    - **Scope guard.** If :func:`_enrichment_is_safe` rejects the (freshly
      re-read) body edit (non-additive or references a protected file), do NOT
      enrich; escalate instead.

    When all pass, the gate:

    1. Re-reads the issue body immediately before the edit (:func:`_current_issue
       _body`) so a concurrent change is not clobbered by a stale full replace.
    2. Records the enrichment ATTEMPT (``readiness_enrichment_attempts``) -- every
       attempt counts toward the cap, whether or not the edit then lands.
    3. Rewrites the body in-place (``gh.edit_issue_body``). ONLY on success does it
       record the ``readiness_enrichments`` loop-prevention SUCCESS marker AND post
       the provenance comment -- co-located so a FAILED edit posts no comment (no
       comment spam) and records no success marker (retries next tick, bounded by
       the cap). The issue stays ``factory:accepted``; because the enriched body
       now states the annotation clause, the next tick re-judges it TRACTABLE and
       admits.

    Every gh call is wrapped try/except-log so a transient failure never crashes
    the tick. No readiness VERDICT is recorded here (the enriched body's fresh
    spec-hash re-judges next tick).
    """
    # Loop guard: a prior SUCCESSFUL enrichment for this issue that did not flip
    # the verdict -> escalate, do not re-enrich. Checked BEFORE any side effect.
    if state.get_readiness_enrichment(issue_number) is not None:
        _escalate(
            gh,
            state,
            target_repo,
            issue_number,
            verdict,
            comment_body=_enrichment_loop_comment(verdict),
        )
        logger.info(
            "readiness.gate.enrich_loop_escalated",
            extra={"issue_number": issue_number},
        )
        return ReadinessGateResult(
            issue_number=issue_number,
            spec_hash=digest,
            outcome="escalated",
            bucket=verdict.bucket,
            reasoning=verdict.reasoning,
        )

    # Attempt cap: the body edit has failed this many times already for this
    # spec-hash -> escalate rather than retry + re-comment forever (the livelock
    # escape hatch). ``prior_attempts`` counts attempts recorded on EARLIER ticks;
    # a single transient failure (prior < cap) still falls through and retries.
    prior_attempts = state.get_readiness_enrichment_attempts(issue_number, digest)
    if prior_attempts >= _ENRICHMENT_ATTEMPT_CAP:
        _escalate(
            gh,
            state,
            target_repo,
            issue_number,
            verdict,
            comment_body=_enrichment_attempt_cap_comment(verdict, prior_attempts),
        )
        logger.info(
            "readiness.gate.enrich_attempt_cap_escalated",
            extra={"issue_number": issue_number, "attempts": prior_attempts},
        )
        return ReadinessGateResult(
            issue_number=issue_number,
            spec_hash=digest,
            outcome="escalated",
            bucket=verdict.bucket,
            reasoning=verdict.reasoning,
        )

    # 1. Re-read the body immediately before the destructive full-body replace,
    #    then compute the additive new body against that FRESH snapshot.
    old_body = _current_issue_body(gh, target_repo, issue_number, fallback=old_body)
    new_body = old_body + _ENRICHMENT_SEPARATOR + verdict.enrichment

    # 2. Scope guard: refuse a non-additive or protected-file-touching enrichment
    #    (evaluated against the freshly re-read body).
    if not _enrichment_is_safe(old_body, new_body):
        _escalate(
            gh,
            state,
            target_repo,
            issue_number,
            verdict,
            comment_body=_scope_guard_reject_comment(verdict),
        )
        logger.info(
            "readiness.gate.enrich_scope_rejected",
            extra={"issue_number": issue_number},
        )
        return ReadinessGateResult(
            issue_number=issue_number,
            spec_hash=digest,
            outcome="escalated",
            bucket=verdict.bucket,
            reasoning=verdict.reasoning,
        )

    # 3. Record this attempt BEFORE the edit -- every attempt counts toward the
    #    cap, so a persistent edit failure eventually escalates (checked above).
    state.increment_readiness_enrichment_attempts(issue_number, digest)

    # 4. Rewrite the body in-place. ONLY on success: record the loop-prevention
    #    SUCCESS marker AND post the provenance comment (co-located). A transient
    #    edit failure posts NO comment (no spam) and records no marker -- the issue
    #    stays factory:accepted and retries next tick (bounded by the attempt cap).
    try:
        gh.edit_issue_body(target_repo, issue_number, new_body)
    except Exception as exc:  # noqa: BLE001 -- edit failure must not crash the tick
        logger.warning(
            "readiness.gate.enrich_edit_body_failed",
            extra={"issue_number": issue_number, "error": str(exc)},
        )
    else:
        state.record_readiness_enrichment(issue_number, digest, verdict.enrichment)
        try:
            gh.comment(
                target_repo, issue_number, _enrichment_provenance_comment(verdict.enrichment)
            )
        except Exception as exc:  # noqa: BLE001 -- comment failure must not crash the tick
            logger.warning(
                "readiness.gate.enrich_comment_failed",
                extra={"issue_number": issue_number, "error": str(exc)},
            )

    logger.info(
        "readiness.gate.enriched",
        extra={"issue_number": issue_number},
    )
    return ReadinessGateResult(
        issue_number=issue_number,
        spec_hash=digest,
        outcome="enriched",
        bucket=verdict.bucket,
        reasoning=verdict.reasoning,
    )


def run_readiness_gate(
    gh: ModuleType,
    state: State,
    target_repo: str,
    issue_number: int,
) -> ReadinessGateResult:
    """Run the deterministic readiness gate over one ``factory:accepted`` issue.

    Reads the issue spec (title + body) via ``gh.get_issue`` -- the SAME reader
    triage / ``_pick_action_for_issue`` use -- classifies it with the zero-model
    :class:`~void_furnace.readiness.DeterministicReadinessJudge`, and dispatches
    on the verdict bucket:

    - **INTRACTABLE / BLOCKED** -> escalate to needs-human (label swap +
      recorded transitions + reasoned comment). A forensic verdict row IS
      recorded, but ONLY AFTER the accepted->needs-human swap succeeds -- never
      while the issue is still ``factory:accepted`` (a row on an accepted issue
      would tell the picker to dispatch the coder on work the gate rejected). By
      the time the row lands, the escalated issue has left the picker's accepted
      pool, so the row is forensic-only and never re-admits. If the swap's
      accepted-remove fails, no row is recorded (the issue may still be
      accepted); the already-escalated reconcile drops the leftover accepted
      next tick. The label swap remains the idempotency mechanism.
    - **ENRICHABLE** (Step 4) -> auto-enrich (:func:`_enrich`): append the
      deterministic enrichment clause to the body and post a provenance comment,
      leaving the issue ``factory:accepted`` the entire time (no transient label,
      so a crash mid-enrichment self-heals -- see :func:`_enrich`). Records the
      loop-prevention success marker on a successful edit. Falls back to a human
      escalation if the scope guard, loop guard, or attempt cap rejects. No
      verdict row is recorded (the enriched body re-judges next tick).
    - **TRACTABLE** -> leave accepted + record the verdict so the picker
      dispatches the coder next tick and the gate does not re-run on the same
      spec.

    HOLDOUT: the only input is the issue spec (title + body). Makes NO model
    call and dispatches NO coder. The enrichment is a fixed TEMPLATE (the judge's
    deterministic ``enrichment`` text), never LLM-generated.

    Args:
        gh: The ``github`` module (or a stub exposing ``get_issue`` /
            ``add_label`` / ``remove_label`` / ``comment``).
        state: The :class:`~void_furnace.state.State` handle (verdict +
            label-transition store).
        target_repo: The target repo slug (``owner/name``).
        issue_number: The ``factory:accepted`` issue to gate.

    Returns:
        A :class:`ReadinessGateResult` describing what the gate did.
    """
    issue = gh.get_issue(target_repo, issue_number)
    label_names = _issue_label_names(issue)
    spec = spec_text_from_issue(issue)
    digest = spec_hash(spec)

    # Idempotency short-circuit + state reconcile: an issue that already carries
    # needs-human is operator-owned. Do not re-classify or re-comment. Drop any
    # leftover accepted so the picker stops re-selecting it. Mirrors
    # recovery.case3's idempotent needs-human check + the "reconcile, not just
    # skip" rule (feedback_idempotency_guard_must_reconcile_state).
    if labels.NEEDS_HUMAN in label_names:
        if labels.ACCEPTED in label_names:
            _reconcile_drop_accepted(gh, state, target_repo, issue_number)
        logger.info(
            "readiness.gate.already_escalated",
            extra={"issue_number": issue_number},
        )
        return ReadinessGateResult(
            issue_number=issue_number,
            spec_hash=digest,
            outcome="already-escalated",
            bucket=None,
            reasoning="issue already escalated to needs-human; gate is a no-op",
        )

    verdict = DeterministicReadinessJudge().classify(spec)

    if verdict.bucket in _ESCALATE_BUCKETS:
        accepted_removed = _escalate(gh, state, target_repo, issue_number, verdict)
        # Forensics: record the escalation verdict so a retro can attribute the
        # gate reject in the verdict store -- but ONLY after the swap took the
        # issue out of the accepted pool. A row on a still-accepted issue would
        # tell the picker (via _needs_readiness_gate) to dispatch the coder on
        # work the gate rejected; recording it post-swap keeps that idempotency
        # invariant (the escalated issue has left the accepted pool, so the row
        # is forensic-only and never re-admits). If the accepted-remove failed,
        # record nothing -- the already-escalated reconcile drops the leftover
        # accepted next tick, and no verdict must exist while accepted persists.
        if accepted_removed:
            state.record_readiness_verdict(
                issue_number,
                digest,
                verdict.bucket,
                verdict.confidence,
                verdict.reasoning,
            )
        logger.info(
            "readiness.gate.escalated",
            extra={"issue_number": issue_number, "bucket": verdict.bucket},
        )
        return ReadinessGateResult(
            issue_number=issue_number,
            spec_hash=digest,
            outcome="escalated",
            bucket=verdict.bucket,
            reasoning=verdict.reasoning,
        )

    # ENRICHABLE (Step 4): auto-enrich the spec in-place, then re-admit -- or
    # fall back to escalation if a guard rejects. Appends to the raw issue BODY
    # (an author-written field, same one spec_text_from_issue reads) -- NOT the
    # combined title+body spec, which would duplicate the title into the body.
    # The enriched body's fresh spec-hash re-judges TRACTABLE next tick.
    if verdict.bucket == "ENRICHABLE":
        old_body = issue.get("body") or ""
        return _enrich(gh, state, target_repo, issue_number, old_body, digest, verdict)

    # TRACTABLE: admit. Leave factory:accepted; record the verdict so the
    # picker dispatches the coder next tick (idempotency: the gate does not
    # re-run on the same spec-hash).
    state.record_readiness_verdict(
        issue_number,
        digest,
        verdict.bucket,
        verdict.confidence,
        verdict.reasoning,
    )
    logger.info(
        "readiness.gate.admitted",
        extra={"issue_number": issue_number, "bucket": verdict.bucket},
    )
    return ReadinessGateResult(
        issue_number=issue_number,
        spec_hash=digest,
        outcome="admitted",
        bucket=verdict.bucket,
        reasoning=verdict.reasoning,
    )
