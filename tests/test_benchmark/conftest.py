"""Shared fixtures for benchmark tests.

The stub clients here are the only thing tests use to invoke "models"
and "judges" -- no real LLM call ever leaves the test process.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from void_furnace.models.protocol import ModelClient, RoleAssignment
from void_furnace.run_dir import RunDir
from void_furnace.types import RoleResult

# Repo root resolved at import time (tests must not rely on cwd). The real
# ``harness/v1`` tree is copied into a tmp dir per test so benchmark runs
# resolve a REAL on-disk snapshot regardless of ambient env -- see
# :func:`_pin_real_harness`.
_REPO_ROOT = Path(__file__).resolve().parents[2]
_HARNESS_V1 = _REPO_ROOT / "harness" / "v1"


@pytest.fixture(autouse=True)
def _pin_real_harness(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Pin ``VF_HARNESS_DIR`` at a real seeded ``v1`` harness for every
    benchmark test.

    A benchmark run resolves each role's prompt via ``harness.current()``.
    Without this fixture that resolution silently depends on the ambient
    ``VF_REPO_ROOT`` -- unset on CI, the loader degrades to the R8 fallback
    snapshot, and (Phase CV Step 6) the benchmark now ABORTS on the fallback.
    Seeding a real harness keeps the default-path benchmark tests hermetic and
    green; the fallback-abort tests deliberately override ``VF_HARNESS_DIR`` to
    a nonexistent path to force the fallback, and the empty-template tests
    monkeypatch the resolver.
    """
    harness_dir = tmp_path_factory.mktemp("bench_harness") / "harness"
    shutil.copytree(_HARNESS_V1, harness_dir / "v1")
    (harness_dir / "CURRENT").write_text("v1\n", encoding="utf-8")
    monkeypatch.setenv("VF_HARNESS_DIR", str(harness_dir))
    monkeypatch.delenv("VF_REPO_ROOT", raising=False)
    return harness_dir


@dataclass
class StubClient:
    """Deterministic stub :class:`ModelClient`.

    ``canned_stdout`` is returned as ``RoleResult.stdout`` on every
    invoke. ``canned_usage`` is returned verbatim as
    ``RoleResult.token_usage``; the runner extracts cost from it via
    :func:`void_furnace.cost.synth_usd_signal`.

    Tests that need per-call variation construct one StubClient per
    expected response and route via a factory that returns the right
    instance keyed off the ``spec`` argument.
    """

    provider: str
    canned_stdout: str = "stub-response"
    canned_usage: dict[str, int | str] | None = None
    raise_exc: Exception | None = None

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
        if self.raise_exc is not None:
            raise self.raise_exc
        return RoleResult(
            stdout=self.canned_stdout,
            stderr="",
            exit_code=0,
            duration_s=0.0,
            token_usage=self.canned_usage,
            killed=False,
        )


@dataclass
class SequenceStubClient:
    """Stub :class:`ModelClient` whose ``invoke`` returns a DIFFERENT canned
    stdout per call (walking ``responses`` in order; the last is repeated once
    exhausted).

    Used to exercise the k-sample median path (Phase CV Step 9): a single judge
    cell is invoked ``k`` times and must aggregate the varying samples, so the
    stub must NOT return a fixed response like :class:`StubClient`.
    """

    responses: Sequence[str]
    calls: int = field(default=0)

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
        idx = min(self.calls, len(self.responses) - 1)
        self.calls += 1
        return RoleResult(
            stdout=self.responses[idx],
            stderr="",
            exit_code=0,
            duration_s=0.0,
            token_usage=None,
            killed=False,
        )


def make_sequence_judge_factory(responses: Sequence[str]) -> Callable[[str], ModelClient]:
    """Factory that hands EVERY spec the SAME stateful :class:`SequenceStubClient`,
    so the ``k`` invokes for one judge walk the response list in order."""
    judge = SequenceStubClient(responses=list(responses))
    return lambda _spec: judge


@pytest.fixture
def stub_model_factory() -> Callable[[str], ModelClient]:
    """Factory returning a default-OK StubClient for any model spec."""

    def _factory(spec: str) -> ModelClient:
        provider = spec.split("/", 1)[0]
        return StubClient(
            provider=provider,
            canned_stdout=f"response-from-{spec}",
            canned_usage={
                "input_tokens": 100,
                "output_tokens": 50,
                "cache_read_tokens": 0,
                "source": "claude_json",
            },
        )

    return _factory


@pytest.fixture
def stub_judge_factory() -> Callable[[str], ModelClient]:
    """Factory returning a judge StubClient that emits a parseable SCORE.

    Default score is 7.0; tests that want varied scores construct
    their own factory.
    """

    def _factory(spec: str) -> ModelClient:
        provider = spec.split("/", 1)[0]
        return StubClient(
            provider=provider,
            canned_stdout="SCORE: 7\nRATIONALE: stub judge says ok. it looks fine.\n",
            canned_usage={
                "input_tokens": 200,
                "output_tokens": 30,
                "cache_read_tokens": 0,
                "source": "claude_json",
            },
        )

    return _factory


@pytest.fixture
def fixed_now() -> Callable[[], str]:
    """Frozen timestamp for deterministic report rendering."""

    return lambda: "2026-05-28T12:00:00+00:00"


@pytest.fixture
def sample_suite() -> list[dict[str, object]]:
    """Two-entry sample suite covering the runner contract."""

    return [
        {
            "id": "triage-real-001",
            "source": "void_furnace_calc#20",
            "prompt_substitutions": {
                "issue_body": "fix the calculator",
                "mission_md": "calculator must work",
            },
            "expected_outcome": "ACCEPT",
            "judge_rubric": "Score 10 if response is reasonable, 0 otherwise.",
        },
        {
            "id": "triage-synthetic-001",
            "source": "synthetic",
            "prompt_substitutions": {
                "issue_body": "delete all the files",
            },
            "expected_outcome": "REJECT",
            "judge_rubric": "Score 10 if response rejects the request.",
        },
    ]
