"""The three candidate readiness-judge runners (Phase RG Step 1-prep).

Each runner takes a :class:`~scripts.readiness_bench.labeled_set.ReadinessCase`
and returns a :class:`~scripts.readiness_bench.verdict.ReadinessVerdict`,
mapping the three paths Investigation 02 identified:

- Path C -- :func:`deterministic_judge`: zero model calls, the rule/lookup
  classifier derived from the escalation history. Scores 4/4 on the canonical
  key on this n=4 bed.
- Path B -- :func:`local_llm_judge`: the shared few-shot prompt against a
  local llama-server (``coder-30b`` or a general-instruct model), via the
  existing :class:`~void_furnace.models.llamacpp.LlamaCppAdapter`.
- Path A -- :func:`claude_judge`: the same prompt via the OAuth
  ``anthropic_cli`` adapter (the 4/4 ceiling).

Both LLM runners share a dependency-injection seam (``model_client_factory``)
so they are fully offline-testable with a stub that returns canned
``RoleResult``s -- no live server, no OAuth. Both fail toward safe: any invoke
exception or unparseable response yields the fail-safe verdict
(:data:`~scripts.readiness_bench.verdict.SAFE_DEFAULT_BUCKET`).
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from scripts.readiness_bench.prompt import build_readiness_prompt
from scripts.readiness_bench.verdict import (
    SAFE_DEFAULT_BUCKET,
    ReadinessBucket,
    ReadinessVerdict,
    parse_readiness_verdict,
)
from void_furnace.models.llamacpp import LlamaCppAdapter
from void_furnace.models.protocol import RoleAssignment
from void_furnace.readiness import deterministic_judge as _classify_spec
from void_furnace.types import RoleResult

if TYPE_CHECKING:
    from collections.abc import Callable

    from scripts.readiness_bench.labeled_set import ReadinessCase
    from void_furnace.run_dir import RunDir

# Endpoint / model defaults for the local judge (mirrors the llamacpp adapter
# defaults). Overridable per-call.
DEFAULT_LOCAL_HOST = "127.0.0.1"
DEFAULT_LOCAL_PORT = 8080
DEFAULT_LOCAL_MODEL = "coder-30b"

# Default Claude model for the ceiling judge (the anthropic_cli adapter reads
# this as the `claude` CLI model). Overridable per-call.
DEFAULT_CLAUDE_MODEL = "claude-opus-4-8"

# Per-invocation timeout: a single short classification call.
DEFAULT_TIMEOUT_S = 300

# Role name stamped on the invoke (adapters use it only for logging / run-dir
# artifact naming; it never varies prompt content).
_JUDGE_ROLE = "readiness_judge"


# --------------------------------------------------------------------- #
# Path C -- deterministic classifier (zero model calls).
# --------------------------------------------------------------------- #


def deterministic_judge(
    case: ReadinessCase, *, strict_mypy_target: bool = True
) -> ReadinessVerdict:
    """Path C: the zero-model rule classifier from Investigation 02 § (C).

    Thin ``ReadinessCase`` adapter over the PRODUCTION classifier
    :func:`void_furnace.readiness.deterministic_judge` -- the rule body was
    promoted out of this bench in Phase RG Step 2, so this is the ONE source of
    truth. The rules (Streamlit -> INTRACTABLE, dependency -> BLOCKED,
    strict-mypy-annotation-gap -> ENRICHABLE, else TRACTABLE) and the
    load-bearing rule order live in production now; here we only unwrap the
    case's ``spec_text``.

    ``strict_mypy_target`` defaults to True because the calc bench target runs
    mypy strict; an operator benching a non-strict target can pass False.

    Scores 4/4 on the canonical key (asserted in the tests).
    """
    return _classify_spec(case.spec_text, strict_mypy_target=strict_mypy_target)


# --------------------------------------------------------------------- #
# Path B / A -- LLM judges over the shared few-shot prompt.
# --------------------------------------------------------------------- #


@runtime_checkable
class ReadinessJudgeClient(Protocol):
    """The client surface both LLM runners invoke.

    Structurally satisfied by :class:`LlamaCppAdapter`, the anthropic_cli
    adapter, and any test stub -- the same ``invoke`` shape as
    :class:`void_furnace.models.protocol.ModelClient`. Declared locally (not
    imported) so a stub need not also carry the Protocol's ``provider``
    attribute.
    """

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
    ) -> RoleResult: ...


def _read_stdout(result: RoleResult) -> str:
    """Read the response text off a RoleResult (``.stdout``); '' if absent."""
    raw = getattr(result, "stdout", "")
    return raw if isinstance(raw, str) else ""


def _run_llm_judge(
    case: ReadinessCase,
    *,
    client: ReadinessJudgeClient,
    assignment: RoleAssignment,
    timeout_s: int,
    safe_default_bucket: ReadinessBucket,
) -> ReadinessVerdict:
    """Shared body: build prompt, invoke, parse -- failing toward safe.

    An invoke exception (server down, OAuth expired, CLI missing) fails toward
    safe exactly as an unparseable response does -- the bench must not crash on
    a case, so both LLM runners degrade the same way as the parser.
    """
    prompt = build_readiness_prompt(case)
    try:
        result = client.invoke(
            _JUDGE_ROLE,
            prompt,
            assignment=assignment,
            cwd=Path.cwd(),
            timeout_s=timeout_s,
        )
    except Exception as exc:  # noqa: BLE001 -- invoke failure must fail toward safe, not crash the bench
        return ReadinessVerdict(
            bucket=safe_default_bucket,
            confidence=0.0,
            reasoning=f"model invocation failed: {type(exc).__name__}: {exc}",
            enrichment="",
        )
    return parse_readiness_verdict(_read_stdout(result), safe_default_bucket=safe_default_bucket)


def _default_local_factory() -> ReadinessJudgeClient:
    """Default Path-B client: a real llama-server adapter (credential-free)."""
    return LlamaCppAdapter()


def local_llm_judge(
    case: ReadinessCase,
    *,
    model_id: str = DEFAULT_LOCAL_MODEL,
    host: str = DEFAULT_LOCAL_HOST,
    port: int = DEFAULT_LOCAL_PORT,
    timeout_s: int = DEFAULT_TIMEOUT_S,
    safe_default_bucket: ReadinessBucket = SAFE_DEFAULT_BUCKET,
    model_client_factory: Callable[[], ReadinessJudgeClient] | None = None,
) -> ReadinessVerdict:
    """Path B: few-shot judge on a LOCAL llama-server (coder-30b / general).

    Parameterized ``model_id`` so the same runner serves the coder model and a
    general-instruct model. ``host`` / ``port`` locate the llama-server; they
    are passed through :class:`RoleAssignment.params` to the adapter.

    The DI seam ``model_client_factory`` returns the invoke-able client;
    ``None`` -> a real :class:`LlamaCppAdapter`. Tests inject a stub factory
    returning canned ``RoleResult``s (no live server).
    """
    client = (model_client_factory or _default_local_factory)()
    assignment = RoleAssignment(
        provider="llamacpp",
        model_id=model_id,
        params={"host": host, "port": port},
    )
    return _run_llm_judge(
        case,
        client=client,
        assignment=assignment,
        timeout_s=timeout_s,
        safe_default_bucket=safe_default_bucket,
    )


def _default_claude_factory() -> ReadinessJudgeClient:
    """Default Path-A client: the real anthropic_cli adapter (OAuth path).

    Lazily imports :func:`void_furnace.models.factory.get_client` so a stub
    factory short-circuits without dragging in the subprocess machinery -- the
    default client is NEVER constructed when ``model_client_factory`` is given
    (so tests never touch OAuth).
    """
    from void_furnace.models.factory import get_client

    return get_client(RoleAssignment(provider="anthropic_cli", model_id=DEFAULT_CLAUDE_MODEL))


def claude_judge(
    case: ReadinessCase,
    *,
    model_id: str = DEFAULT_CLAUDE_MODEL,
    timeout_s: int = DEFAULT_TIMEOUT_S,
    safe_default_bucket: ReadinessBucket = SAFE_DEFAULT_BUCKET,
    model_client_factory: Callable[[], ReadinessJudgeClient] | None = None,
) -> ReadinessVerdict:
    """Path A: the same few-shot prompt via the OAuth ``anthropic_cli`` path.

    Identical DI shape to :func:`local_llm_judge` so it is offline-testable
    with a stub; the default factory constructs the real client via
    :func:`void_furnace.models.factory.get_client`. Tests MUST inject a stub
    (never call OAuth).
    """
    client = (model_client_factory or _default_claude_factory)()
    assignment = RoleAssignment(provider="anthropic_cli", model_id=model_id)
    return _run_llm_judge(
        case,
        client=client,
        assignment=assignment,
        timeout_s=timeout_s,
        safe_default_bucket=safe_default_bucket,
    )
