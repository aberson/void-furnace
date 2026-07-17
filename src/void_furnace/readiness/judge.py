"""The deterministic readiness classifier + its pluggable judge seam (Phase RG Step 2).

Promotes the zero-model readiness classifier from the research bench
(``scripts/readiness_bench/judges.py`` -- Investigation 02 § "Path C") into
production as the ONE source of truth. The bench now imports
:func:`deterministic_judge` from here (adapting its ``ReadinessCase`` to the
``spec_text`` interface) rather than carrying a duplicate rule body.

Two shapes ship here:

- :class:`ReadinessJudge` -- a :class:`typing.Protocol` seam with a single
  ``classify(spec_text) -> ReadinessVerdict`` method, so a stronger judge (an
  LLM-backed one) can swap in later WITHOUT re-plumbing the gate around it.
- :class:`DeterministicReadinessJudge` -- the v1 implementation, delegating to
  the module-level :func:`deterministic_judge` function.

NON-GOAL (explicit, load-bearing): this judge makes ZERO model calls. It reads
no ``models.toml``, never calls ``harness.resolve_assignment``, spawns no
subprocess, and needs neither OAuth nor an ``ANTHROPIC_API_KEY``. A zero-model
judge is inherently v5-safe and cannot hit the #246 open-runtime freeze-out --
there is no model to route, so nothing to freeze out. The :class:`ReadinessJudge`
protocol is the seam where a *future* LLM-backed judge would add model routing;
the deterministic v1 needs none.
"""

from __future__ import annotations

import re
from typing import Protocol, runtime_checkable

from void_furnace.readiness.verdict import ReadinessVerdict

# The standard enrichment: the strict-mypy full-annotation clause that fixed
# calc#191 -> #193 in production (Investigation 01 / 02). Emitted as the
# ``enrichment`` of an ENRICHABLE verdict.
ENRICHMENT_STRICT_MYPY = (
    "mypy runs strict=true -- every function MUST have full parameter and return "
    "type annotations. Mirror the fully-annotated ops.py and annotate e.g. "
    "`def main() -> None:`."
)

# A standalone lowercase `ui` token (import / usage of the intractable UI
# module), the marker that a dependency lands on the UI surface. Case-sensitive
# so prose like "UI (Issue 3)" under an out-of-scope heading does NOT match.
_UI_DEP_RE = re.compile(r"\bui\b")


def _mentions_streamlit(spec: str) -> bool:
    return "streamlit" in spec.lower()


def _declares_dependency(spec: str) -> bool:
    low = spec.lower()
    return "depends on" in low or "must be merged first" in low


def _depends_on_blocking(spec: str) -> bool:
    """True iff the spec depends on unmerged / intractable work.

    Detected as: an explicit dependency declaration AND either a reference to
    the intractable UI surface (a standalone lowercase ``ui`` token, i.e. an
    import/usage of ``ui``) OR explicit "not yet merged" / "unmerged" language.
    This keeps ``cli`` (depends only on the tractable ``ops``, no ``ui``
    reference) out of BLOCKED while ``identity`` (imports ``ui``) lands in it.
    """
    if not _declares_dependency(spec):
        return False
    low = spec.lower()
    if "not yet merged" in low or "unmerged" in low:
        return True
    return _UI_DEP_RE.search(spec) is not None


def _has_annotation_clause(spec: str) -> bool:
    """True iff the spec already states type annotations (so it is not a gap).

    Signals: a return-annotation arrow ``->`` appears in the spec's code, or
    the word "annotat" (annotate/annotation) / "type hint" appears.
    """
    low = spec.lower()
    return "->" in spec or "annotat" in low or "type hint" in low


def deterministic_judge(spec_text: str, *, strict_mypy_target: bool = True) -> ReadinessVerdict:
    """The zero-model rule classifier from Investigation 02 § (C).

    Rules, in order (the order is LOAD-BEARING -- Streamlit is checked before
    the dependency rule so the UI archetype, which also declares a dependency
    on ops, still lands in INTRACTABLE):

    1. spec touches Streamlit / a UI surface -> INTRACTABLE.
    2. spec depends on one or more unmerged / intractable issues -> BLOCKED.
    3. target is strict-mypy AND the spec has no type-annotation clause
       -> ENRICHABLE (with the strict-mypy enrichment text).
    4. else -> TRACTABLE.

    Rule 4 is the fail-toward-ADMIT direction: a spec matching no reject/enrich
    rule is a novel-but-plausible issue, so it is admitted (TRACTABLE) rather
    than falsely rejected. (This is the mirror image of the *parser's*
    fail-toward-escalate: the parser distrusts a malformed LLM response, while
    the classifier trusts a well-formed spec it has no reason to reject.)

    ``strict_mypy_target`` defaults to True because the calc target runs mypy
    strict; a caller classifying for a non-strict target can pass False.

    Args:
        spec_text: The issue spec / body to classify.
        strict_mypy_target: Whether the target enforces ``mypy --strict`` (so a
            missing annotation clause is an ENRICHABLE gap).

    Returns:
        A :class:`ReadinessVerdict` with ``confidence=1.0`` (a matched rule).
    """
    spec = spec_text
    if _mentions_streamlit(spec):
        return ReadinessVerdict(
            bucket="INTRACTABLE",
            confidence=1.0,
            reasoning=(
                "Spec builds a Streamlit / UI surface, outside the open coder's reliable envelope."
            ),
            enrichment="",
        )
    if _depends_on_blocking(spec):
        return ReadinessVerdict(
            bucket="BLOCKED",
            confidence=1.0,
            reasoning="Spec depends on unmerged / not-yet-tractable work (incl. the UI surface).",
            enrichment="",
        )
    if strict_mypy_target and not _has_annotation_clause(spec):
        return ReadinessVerdict(
            bucket="ENRICHABLE",
            confidence=1.0,
            reasoning=(
                "Tractable except the strict-mypy target needs full annotations the "
                "spec never states; the open coder cannot infer them."
            ),
            enrichment=ENRICHMENT_STRICT_MYPY,
        )
    return ReadinessVerdict(
        bucket="TRACTABLE",
        confidence=1.0,
        reasoning="Pure, self-contained, well-specified work inside the coder's envelope.",
        enrichment="",
    )


@runtime_checkable
class ReadinessJudge(Protocol):
    """The readiness-gate judge seam.

    A single-method structural protocol: any object with a
    ``classify(spec_text) -> ReadinessVerdict`` method IS a ``ReadinessJudge``.
    :class:`DeterministicReadinessJudge` is the v1; a future LLM-backed judge
    can implement the same method and swap in at the gate WITHOUT re-plumbing.

    Declared ``@runtime_checkable`` so ``isinstance(x, ReadinessJudge)`` works
    (it checks for the ``classify`` method's presence, not its signature).
    """

    def classify(self, spec_text: str) -> ReadinessVerdict: ...


class DeterministicReadinessJudge:
    """Zero-model :class:`ReadinessJudge`: the deterministic rule classifier.

    Wraps the module-level :func:`deterministic_judge` behind the protocol's
    ``classify`` method so it is drop-in swappable with a future LLM judge.
    Makes NO model calls (see the module docstring's non-goal): construction and
    classification are pure, so it is inherently v5-safe.

    Args:
        strict_mypy_target: Whether the target enforces ``mypy --strict`` (so a
            missing annotation clause is an ENRICHABLE gap). Defaults to True to
            match the calc target; pass False for a non-strict target.
    """

    def __init__(self, *, strict_mypy_target: bool = True) -> None:
        self.strict_mypy_target = strict_mypy_target

    def classify(self, spec_text: str) -> ReadinessVerdict:
        """Classify ``spec_text`` into a :class:`ReadinessVerdict` (zero model calls)."""
        return deterministic_judge(spec_text, strict_mypy_target=self.strict_mypy_target)
