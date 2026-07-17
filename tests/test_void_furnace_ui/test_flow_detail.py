"""Integration tests for the Flow page's verdict-chip rendering.

The plan's Done-when for R3 reads "test asserts the verdict parser is
called per PR comment". Post-collapse the Flow surface lives in
``src/void_furnace_ui/app.py`` (it IS the landing page). We load that
file via importlib with ``streamlit`` + ``streamlit_autorefresh``
pre-stubbed in ``sys.modules`` so the page's top-level
``st.set_page_config(...)`` + ``main()`` don't blow up. Then we drive
``_render_pr_comments_inline`` directly with a fake ``GhRunner`` that
returns three synthetic ``PrComment`` rows.

We monkeypatch ``parse_critic_comment`` (as imported INTO the page
module, not at its source) and assert the parser is invoked once per
comment.
"""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from void_furnace.config import Config
from void_furnace.critic_parse import CriticVerdict
from void_furnace.labels import LabelGroup
from void_furnace.operator_overrides import OperatorOverridesLedger
from void_furnace_ui.services._dwell import compute_status
from void_furnace_ui.services._gh import PrComment
from void_furnace_ui.services.flow_state import IssueStage

# ---------------------------------------------------------------------------
# Stub Streamlit + autorefresh modules so importing app.py (Flow) succeeds
# without the real streamlit dependency. The page's top-level
# `st.set_page_config(...)` + `main()` both fire on import; the stub
# captures every call without rendering.
# ---------------------------------------------------------------------------


class _StreamlitStub:
    """Minimal `streamlit`-shaped stub.

    Each attribute returns either a no-op callable, a context-manager
    that records its label, or a stand-in for ``st.session_state``. The
    `markdown` / `caption` / `code` / `title` / `info` / `warning`
    calls accumulate into ``calls`` so a test can assert which renders
    happened in what order.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.session_state: dict[str, Any] = {}

    def _record(self, name: str) -> Any:
        def _inner(*args: Any, **kwargs: Any) -> Any:
            self.calls.append((name, args, kwargs))
            # Return self so chained calls like `st.navigation(...).run()`
            # don't crash on `None.run`. Stubbed `.run` is itself a
            # recorded no-op via the same `_record` path.
            return self

        return _inner

    def __getattr__(self, name: str) -> Any:
        # Streamlit's namespace is enormous; record every call by name.
        # Special-case context managers below.
        if name == "columns":
            # ``st.columns(n)`` (or ``st.columns([w1, w2, ...])``) returns a
            # SEQUENCE of column objects the caller unpacks
            # (``c1, c2 = st.columns(2)``) and calls methods on
            # (``c1.metric(...)``). Return a list of recording stubs so both
            # the unpack and the per-column method calls work + record.
            return self._columns_factory(name)
        if name in {"expander", "container", "spinner", "form"}:
            return self._cm_factory(name)
        if name in {"cache_data", "cache_resource"}:
            return self._cache_decorator_factory(name)
        if name == "session_state":
            return self.session_state
        return self._record(name)

    def _columns_factory(self, name: str) -> Any:
        owner = self

        def _make_columns(spec: Any = 1, *args: Any, **kwargs: Any) -> list[Any]:
            owner.calls.append((name, (spec, *args), kwargs))
            count = spec if isinstance(spec, int) else len(spec)
            return [owner._cm_factory(f"{name}[{i}]")() for i in range(count)]

        return _make_columns

    def _cache_decorator_factory(self, name: str) -> Any:
        """Passthrough stand-in for ``st.cache_data`` / ``st.cache_resource``.

        Streamlit's caching decorators support BOTH bare-decorator
        (``@st.cache_data``) and parametrized (``@st.cache_data(ttl=...)``)
        forms. The app.py F5 helpers use the parametrized form. In tests we
        don't want real caching (cross-test cache bleed); this returns the
        wrapped function unchanged so the call goes straight through.
        """
        owner = self

        def _decorator_or_factory(*args: Any, **kwargs: Any) -> Any:
            # Bare-decorator form: @st.cache_data applied directly to a fn.
            if len(args) == 1 and callable(args[0]) and not kwargs:
                owner.calls.append((name, args, kwargs))
                return args[0]

            # Parametrized form: @st.cache_data(ttl=...) -> returns a
            # decorator that returns the wrapped fn unchanged.
            owner.calls.append((name, args, kwargs))

            def _wrap(func: Any) -> Any:
                return func

            return _wrap

        return _decorator_or_factory

    def _cm_factory(self, name: str) -> Any:
        owner = self

        class _CM:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                owner.calls.append((name, args, kwargs))

            def __enter__(self) -> Any:
                return self

            def __exit__(self, *exc: object) -> None:
                return None

            def __getattr__(self, attr: str) -> Any:
                # Column objects support method calls (``col.metric(...)``,
                # ``col.markdown(...)``). Route them through the owner's
                # recorder so the test sees them and the call doesn't crash.
                return owner._record(attr)

        return _CM


@pytest.fixture
def streamlit_stub(monkeypatch: pytest.MonkeyPatch) -> Iterator[_StreamlitStub]:
    """Install a streamlit stub in sys.modules for the duration of one test.

    Also installs a no-op ``streamlit_autorefresh`` module so the page's
    ``from streamlit_autorefresh import st_autorefresh`` succeeds.
    """
    stub = _StreamlitStub()
    fake_streamlit = ModuleType("streamlit")
    for attr in dir(stub):
        if attr.startswith("_"):
            continue
        setattr(fake_streamlit, attr, getattr(stub, attr))
    # __getattr__ on a module is honored by Python -> route unknown
    # attribute lookups through the stub.
    fake_streamlit.__getattr__ = stub.__getattr__  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "streamlit", fake_streamlit)

    fake_autorefresh = ModuleType("streamlit_autorefresh")

    def _st_autorefresh(*_args: Any, **_kwargs: Any) -> int:
        return 0

    fake_autorefresh.st_autorefresh = _st_autorefresh  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "streamlit_autorefresh", fake_autorefresh)

    yield stub


# ---------------------------------------------------------------------------
# Page-module loader. Uses importlib so we get a fresh module instance
# per test (the module's `main()` runs on import; our streamlit stub
# absorbs the calls).
# ---------------------------------------------------------------------------


def _load_flow_page(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Load `src/void_furnace_ui/app.py` as a fresh module.

    The Flow surface lives in app.py post-collapse (it IS the landing
    page). Stubs out `collect_issue_stages` first so the top-level
    `main()` call (which fires on import) doesn't try to reach the
    live state.db or run gh. Returns the imported module.
    """
    repo_root = Path(__file__).resolve().parent.parent.parent
    flow_path = repo_root / "src" / "void_furnace_ui" / "app.py"
    assert flow_path.is_file(), f"expected Flow page at {flow_path}"

    # Stub the upstream collector so main() doesn't try to read state.db.
    from void_furnace_ui.services import flow_state as fs_mod

    monkeypatch.setattr(fs_mod, "collect_issue_stages", lambda *_a, **_kw: ())

    # Stub GhRunner so main()'s top-level construction doesn't error in
    # constrained envs (gh on PATH not required to construct, but we
    # also don't want it ever invoked at import time).
    from void_furnace_ui.services import _gh as gh_mod

    class _NoopGh:
        def __init__(self, *_a: Any, **_kw: Any) -> None: ...

        def list_issues(self, *_a: Any, **_kw: Any) -> tuple[Any, ...]:
            return ()

        def get_pr_number_for_issue(self, *_a: Any, **_kw: Any) -> int | None:
            return None

        def get_pr_comments(self, *_a: Any, **_kw: Any) -> tuple[Any, ...]:
            return ()

    monkeypatch.setattr(gh_mod, "GhRunner", _NoopGh)

    spec = importlib.util.spec_from_file_location("flow_page_under_test", flow_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# Fake GhRunner for the unit-level _render_pr_comments_inline call.
# ---------------------------------------------------------------------------


@dataclass
class _FakeGh:
    """Returns canned PR-number + PR-comments; records call counts."""

    pr_number: int | None
    comments: tuple[PrComment, ...]
    pr_number_calls: list[tuple[str, int]] = field(default_factory=list)
    pr_comments_calls: list[tuple[str, int, int]] = field(default_factory=list)

    def get_pr_number_for_issue(self, repo: str, issue_number: int) -> int | None:
        self.pr_number_calls.append((repo, issue_number))
        return self.pr_number

    def get_pr_comments(self, repo: str, pr_number: int, limit: int = 10) -> tuple[PrComment, ...]:
        self.pr_comments_calls.append((repo, pr_number, limit))
        return self.comments


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_verdict_parser_called_per_pr_comment(
    streamlit_stub: _StreamlitStub,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The plan's R3 Done-when: parser is invoked once per PR comment.

    Loads the Flow page module with streamlit stubbed, swaps the
    page-local ``parse_critic_comment`` for a counting fake, then calls
    ``_render_pr_comments_inline`` with 3 synthetic comments. Asserts
    the parser was called 3 times.
    """
    flow_mod = _load_flow_page(monkeypatch)

    parse_call_bodies: list[str] = []

    def _counting_parser(body: str, **kwargs: Any) -> CriticVerdict:
        parse_call_bodies.append(body)
        return CriticVerdict(
            verdict="PASS",
            reason="all gates green",
            head_sha="",
            posted_at="",
            raw_body=body,
        )

    monkeypatch.setattr(flow_mod, "parse_critic_comment", _counting_parser)

    config = Config(
        state_dir=tmp_path / "state",
        runs_dir=tmp_path / "runs",
        telemetry_dir=tmp_path / "telemetry",
        lock_dir=tmp_path / "lock",
        factory_repo="aberson/void_furnace",
        target_repo="aberson/void_furnace_calc",
        daily_budget_usd=10.0,
        claude_bin="/nonexistent/claude",
    )
    fake_gh = _FakeGh(
        pr_number=42,
        comments=(
            PrComment(author="alice", body="critic body 1", created_at="2026-05-21T00:00:00Z"),
            PrComment(author="bob", body="critic body 2", created_at="2026-05-21T00:01:00Z"),
            PrComment(author="alice", body="critic body 3", created_at="2026-05-21T00:02:00Z"),
        ),
    )

    flow_mod._render_pr_comments_inline(config, fake_gh, 100)

    assert len(parse_call_bodies) == 3
    assert parse_call_bodies == ["critic body 3", "critic body 2", "critic body 1"]
    # The fake gh was hit exactly the expected pair of times: one
    # lookup for the PR number, one fetch for the comments.
    assert fake_gh.pr_number_calls == [("aberson/void_furnace_calc", 100)]
    assert fake_gh.pr_comments_calls == [("aberson/void_furnace_calc", 42, 10)]


def test_verdict_chip_rendered_for_pass_comment(
    streamlit_stub: _StreamlitStub,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """When the parser returns a recognized verdict, the page renders the
    chip via st.markdown(..., unsafe_allow_html=True).
    """
    flow_mod = _load_flow_page(monkeypatch)

    def _always_pass(body: str, **_kw: Any) -> CriticVerdict:
        return CriticVerdict(
            verdict="PASS",
            reason="all gates green",
            head_sha="",
            posted_at="",
            raw_body=body,
        )

    monkeypatch.setattr(flow_mod, "parse_critic_comment", _always_pass)

    config = Config(
        state_dir=tmp_path / "state",
        runs_dir=tmp_path / "runs",
        telemetry_dir=tmp_path / "telemetry",
        lock_dir=tmp_path / "lock",
        factory_repo="aberson/void_furnace",
        target_repo="aberson/void_furnace_calc",
        daily_budget_usd=10.0,
        claude_bin="/nonexistent/claude",
    )
    fake_gh = _FakeGh(
        pr_number=42,
        comments=(
            PrComment(
                author="critic-bot",
                body="VERDICT: PASS\nREASON: all gates green",
                created_at="2026-05-21T00:00:00Z",
            ),
        ),
    )

    flow_mod._render_pr_comments_inline(config, fake_gh, 100)

    # Verify a markdown call landed with unsafe_allow_html=True AND
    # the chip's body color hex. Per `_render._VERDICT_CHIP_COLORS`,
    # PASS = #16a34a.
    chip_calls = [
        call
        for call in streamlit_stub.calls
        if call[0] == "markdown"
        and call[2].get("unsafe_allow_html") is True
        and "#16a34a" in (call[1][0] if call[1] else "")
    ]
    assert len(chip_calls) == 1, (
        f"expected exactly one unsafe_allow_html markdown call for PASS chip; "
        f"got {len(chip_calls)} chip calls out of {len(streamlit_stub.calls)} "
        f"total markdown invocations"
    )


def test_no_verdict_chip_for_parse_failure_comment(
    streamlit_stub: _StreamlitStub,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Non-critic comments (parser returns reason='parse_failure') get
    NO verdict chip -- the page should fall through to the bare
    st.markdown(c.body) render only.
    """
    flow_mod = _load_flow_page(monkeypatch)

    def _always_parse_failure(body: str, **_kw: Any) -> CriticVerdict:
        return CriticVerdict(
            verdict="NEEDS_FIX",
            reason="parse_failure",
            head_sha="",
            posted_at="",
            raw_body=body,
        )

    monkeypatch.setattr(flow_mod, "parse_critic_comment", _always_parse_failure)

    config = Config(
        state_dir=tmp_path / "state",
        runs_dir=tmp_path / "runs",
        telemetry_dir=tmp_path / "telemetry",
        lock_dir=tmp_path / "lock",
        factory_repo="aberson/void_furnace",
        target_repo="aberson/void_furnace_calc",
        daily_budget_usd=10.0,
        claude_bin="/nonexistent/claude",
    )
    fake_gh = _FakeGh(
        pr_number=42,
        comments=(
            PrComment(
                author="user-bot",
                body="just a regular comment, no VERDICT marker",
                created_at="2026-05-21T00:00:00Z",
            ),
        ),
    )

    flow_mod._render_pr_comments_inline(config, fake_gh, 100)

    # No call should have unsafe_allow_html=True (the chip is the only
    # such call inside _render_pr_comments_inline).
    chip_calls = [
        call
        for call in streamlit_stub.calls
        if call[0] == "markdown" and call[2].get("unsafe_allow_html") is True
    ]
    assert chip_calls == [], (
        f"expected NO verdict chip when parser returns parse_failure; got {chip_calls}"
    )


# ---------------------------------------------------------------------------
# J6: read-only triage-judge verdict annotation in _render_detail_view.
# ---------------------------------------------------------------------------


def _mk_stage(
    issue_number: int,
    *,
    triage_verdict: dict[str, Any] | None = None,
    readiness_verdict: dict[str, Any] | None = None,
    readiness_enrichment: dict[str, Any] | None = None,
    stage_label: str | None = "factory:needs-human",
    group: LabelGroup = LabelGroup.ESCALATION,
) -> IssueStage:
    """Build a fully-populated IssueStage with the supplied verdict fields.

    Mirrors the field set collect_issue_stages constructs; only the
    triage_verdict / readiness_verdict / readiness_enrichment (and
    stage_label/group, for realism) vary between the annotation tests. No run
    history / lock / retry budget so _render_detail_view falls through to the
    simple "no run history" branch.
    """
    return IssueStage(
        issue_number=issue_number,
        title="stuck escalation",
        labels=(stage_label,) if stage_label else (),
        group=group,
        stage_label=stage_label,
        active_run_id=None,
        active_role=None,
        most_recent_run_id=None,
        most_recent_run_started_at=None,
        fix_attempts=0,
        role_attempts={},
        last_tick_action=None,
        last_tick_decision=None,
        last_tick_at=None,
        current_label_age_seconds=None,
        current_label_status=compute_status(stage_label, None),
        effective_state="needs-human" if stage_label else "unknown",
        effective_group=group,
        conflicted=False,
        triage_verdict=triage_verdict,
        readiness_verdict=readiness_verdict,
        readiness_enrichment=readiness_enrichment,
    )


def _detail_config(tmp_path: Path) -> Config:
    return Config(
        state_dir=tmp_path / "state",
        runs_dir=tmp_path / "runs",
        telemetry_dir=tmp_path / "telemetry",
        lock_dir=tmp_path / "lock",
        factory_repo="aberson/void_furnace",
        target_repo="aberson/void_furnace_calc",
        daily_budget_usd=10.0,
        claude_bin="/nonexistent/claude",
    )


def test_triage_verdict_annotation_rendered_in_detail_view(
    streamlit_stub: _StreamlitStub,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The J6 Done-when: a needs-human issue carrying a triage_verdict gets a
    read-only "Triage verdict" annotation showing bucket + confidence +
    one-line reasoning.
    """
    flow_mod = _load_flow_page(monkeypatch)

    config = _detail_config(tmp_path)
    # No linked PR -> _render_pr_comments_inline short-circuits cleanly.
    fake_gh = _FakeGh(pr_number=None, comments=())
    ledger = OperatorOverridesLedger(tmp_path / "ledger" / "overrides.jsonl")

    stage = _mk_stage(
        100,
        triage_verdict={
            "bucket": "false_reject",
            "confidence": 0.9,
            "reasoning": "validator demanded a cross-seed artifact",
            "head_sha": "abc",
            "recorded_at": "2026-06-02T00:00:00Z",
        },
    )

    flow_mod._render_detail_view(stage, config, fake_gh, ledger)

    # The bucket appears in a markdown call; the reasoning appears in a
    # caption call. Assert both landed (read-only -- no button/action call).
    md_args = [
        str(call[1][0]) for call in streamlit_stub.calls if call[0] == "markdown" and call[1]
    ]
    caption_args = [
        str(call[1][0]) for call in streamlit_stub.calls if call[0] == "caption" and call[1]
    ]
    assert any("Triage verdict" in a and "false_reject" in a for a in md_args), (
        f"expected a 'Triage verdict' markdown mentioning the bucket; got {md_args}"
    )
    assert any("0.90" in a for a in md_args), (
        f"expected the confidence formatted to 2dp in the verdict markdown; got {md_args}"
    )
    assert any("validator demanded a cross-seed artifact" in a for a in caption_args), (
        f"expected the reasoning text in a caption; got {caption_args}"
    )


def test_no_triage_verdict_block_when_verdict_absent(
    streamlit_stub: _StreamlitStub,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A stage with triage_verdict=None renders NO triage-verdict block (no
    markdown call mentioning "Triage verdict").
    """
    flow_mod = _load_flow_page(monkeypatch)

    config = _detail_config(tmp_path)
    fake_gh = _FakeGh(pr_number=None, comments=())
    ledger = OperatorOverridesLedger(tmp_path / "ledger" / "overrides.jsonl")

    stage = _mk_stage(101, triage_verdict=None, stage_label="factory:in-progress")

    flow_mod._render_detail_view(stage, config, fake_gh, ledger)

    verdict_calls = [
        call
        for call in streamlit_stub.calls
        if call[0] in ("markdown", "caption") and call[1] and "Triage verdict" in str(call[1][0])
    ]
    assert verdict_calls == [], (
        f"expected NO triage-verdict block when triage_verdict is None; got {verdict_calls}"
    )


def test_triage_verdict_annotation_renders_partial_dict_without_crash(
    streamlit_stub: _StreamlitStub,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A partial verdict dict (missing confidence/reasoning) still renders the
    bucket without raising -- locks the source's defensive ``.get(...)`` defaults
    (bucket→"", confidence→0.0, reasoning→"") against a future direct-index
    refactor (``verdict["confidence"]``) that would KeyError-crash the page.
    """
    flow_mod = _load_flow_page(monkeypatch)

    config = _detail_config(tmp_path)
    fake_gh = _FakeGh(pr_number=None, comments=())
    ledger = OperatorOverridesLedger(tmp_path / "ledger" / "overrides.jsonl")

    # Only `bucket` present -- confidence + reasoning absent.
    stage = _mk_stage(102, triage_verdict={"bucket": "genuine"})

    # Must not raise despite the missing keys.
    flow_mod._render_detail_view(stage, config, fake_gh, ledger)

    md_args = [
        str(call[1][0]) for call in streamlit_stub.calls if call[0] == "markdown" and call[1]
    ]
    assert any("Triage verdict" in a and "genuine" in a for a in md_args), (
        f"expected the verdict markdown to render the bucket from a partial dict; got {md_args}"
    )
    # Missing confidence falls back to 0.00.
    assert any("0.00" in a for a in md_args), f"expected confidence default 0.00; got {md_args}"


def test_triage_verdict_empty_reasoning_renders_no_caption(
    streamlit_stub: _StreamlitStub,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A verdict with empty reasoning renders the bucket/confidence markdown but
    NO caption -- locks the source's ``if reasoning:`` guard.
    """
    flow_mod = _load_flow_page(monkeypatch)

    config = _detail_config(tmp_path)
    fake_gh = _FakeGh(pr_number=None, comments=())
    ledger = OperatorOverridesLedger(tmp_path / "ledger" / "overrides.jsonl")

    stage = _mk_stage(
        103,
        triage_verdict={"bucket": "mis_scope", "confidence": 0.7, "reasoning": ""},
    )

    flow_mod._render_detail_view(stage, config, fake_gh, ledger)

    md_args = [
        str(call[1][0]) for call in streamlit_stub.calls if call[0] == "markdown" and call[1]
    ]
    assert any("Triage verdict" in a and "mis_scope" in a for a in md_args)
    # The `if reasoning:` guard means empty reasoning emits NO caption. A removed
    # guard would call st.caption(truncate("", 120)) == st.caption("") -- so an
    # empty-string caption arg is the regression signature.
    caption_args = [
        str(call[1][0]) for call in streamlit_stub.calls if call[0] == "caption" and call[1]
    ]
    assert "" not in caption_args, (
        f"empty reasoning must not emit a caption (the `if reasoning:` guard); got {caption_args}"
    )


# ---------------------------------------------------------------------------
# Phase RG Step 5: read-only readiness-gate verdict annotation in
# _render_detail_view (mirrors the J6 triage-verdict annotation tests).
# ---------------------------------------------------------------------------


def test_readiness_verdict_annotation_rendered_in_detail_view(
    streamlit_stub: _StreamlitStub,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An accepted issue carrying a readiness_verdict gets a read-only
    "Readiness verdict" annotation showing bucket + confidence + one-line
    reasoning.
    """
    flow_mod = _load_flow_page(monkeypatch)

    config = _detail_config(tmp_path)
    fake_gh = _FakeGh(pr_number=None, comments=())
    ledger = OperatorOverridesLedger(tmp_path / "ledger" / "overrides.jsonl")

    stage = _mk_stage(
        100,
        readiness_verdict={
            "bucket": "TRACTABLE",
            "confidence": 0.9,
            "reasoning": "well-scoped seed with explicit acceptance criteria",
            "spec_hash": "abc",
            "recorded_at": "2026-07-04T00:00:00Z",
        },
        stage_label="factory:accepted",
        group=LabelGroup.INTAKE,
    )

    flow_mod._render_detail_view(stage, config, fake_gh, ledger)

    md_args = [
        str(call[1][0]) for call in streamlit_stub.calls if call[0] == "markdown" and call[1]
    ]
    caption_args = [
        str(call[1][0]) for call in streamlit_stub.calls if call[0] == "caption" and call[1]
    ]
    assert any("Readiness verdict" in a and "TRACTABLE" in a for a in md_args), (
        f"expected a 'Readiness verdict' markdown mentioning the bucket; got {md_args}"
    )
    assert any("0.90" in a for a in md_args), (
        f"expected the confidence formatted to 2dp in the verdict markdown; got {md_args}"
    )
    assert any("well-scoped seed with explicit acceptance criteria" in a for a in caption_args), (
        f"expected the reasoning text in a caption; got {caption_args}"
    )
    # No enrichment marker on this stage -> no "enriched" indicator.
    assert not any("enriched" in a for a in md_args), (
        f"expected NO 'enriched' indicator when readiness_enrichment is None; got {md_args}"
    )


def test_readiness_verdict_enriched_indicator_when_enriched(
    streamlit_stub: _StreamlitStub,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A readiness verdict with an enrichment marker present appends an
    "enriched" indicator to the verdict markdown.
    """
    flow_mod = _load_flow_page(monkeypatch)

    config = _detail_config(tmp_path)
    fake_gh = _FakeGh(pr_number=None, comments=())
    ledger = OperatorOverridesLedger(tmp_path / "ledger" / "overrides.jsonl")

    stage = _mk_stage(
        101,
        readiness_verdict={
            "bucket": "TRACTABLE",
            "confidence": 0.75,
            "reasoning": "buildable after auto-enrichment",
            "spec_hash": "def",
            "recorded_at": "2026-07-04T00:00:00Z",
        },
        readiness_enrichment={
            "spec_hash": "pre-enrich",
            "enrichment": "Annotate everything (strict mypy).",
            "recorded_at": "2026-07-04T00:00:00Z",
        },
        stage_label="factory:accepted",
        group=LabelGroup.INTAKE,
    )

    flow_mod._render_detail_view(stage, config, fake_gh, ledger)

    md_args = [
        str(call[1][0]) for call in streamlit_stub.calls if call[0] == "markdown" and call[1]
    ]
    assert any("Readiness verdict" in a and "enriched" in a for a in md_args), (
        f"expected the 'enriched' indicator on the verdict markdown; got {md_args}"
    )


def test_no_readiness_verdict_block_when_verdict_absent(
    streamlit_stub: _StreamlitStub,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A stage with readiness_verdict=None renders NO readiness-verdict block
    (no markdown call mentioning "Readiness verdict") -- and does NOT crash.
    """
    flow_mod = _load_flow_page(monkeypatch)

    config = _detail_config(tmp_path)
    fake_gh = _FakeGh(pr_number=None, comments=())
    ledger = OperatorOverridesLedger(tmp_path / "ledger" / "overrides.jsonl")

    stage = _mk_stage(102, readiness_verdict=None, stage_label="factory:in-progress")

    flow_mod._render_detail_view(stage, config, fake_gh, ledger)

    verdict_calls = [
        call
        for call in streamlit_stub.calls
        if call[0] in ("markdown", "caption") and call[1] and "Readiness verdict" in str(call[1][0])
    ]
    assert verdict_calls == [], (
        f"expected NO readiness-verdict block when readiness_verdict is None; got {verdict_calls}"
    )


def test_readiness_verdict_annotation_renders_partial_dict_without_crash(
    streamlit_stub: _StreamlitStub,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A partial verdict dict (missing confidence/reasoning) still renders the
    bucket without raising -- locks the source's defensive ``.get(...)`` defaults
    (bucket->"", confidence->0.0, reasoning->"") against a future direct-index
    refactor that would KeyError-crash the page.
    """
    flow_mod = _load_flow_page(monkeypatch)

    config = _detail_config(tmp_path)
    fake_gh = _FakeGh(pr_number=None, comments=())
    ledger = OperatorOverridesLedger(tmp_path / "ledger" / "overrides.jsonl")

    # Only `bucket` present -- confidence + reasoning absent.
    stage = _mk_stage(
        103,
        readiness_verdict={"bucket": "TRACTABLE"},
        stage_label="factory:accepted",
        group=LabelGroup.INTAKE,
    )

    # Must not raise despite the missing keys.
    flow_mod._render_detail_view(stage, config, fake_gh, ledger)

    md_args = [
        str(call[1][0]) for call in streamlit_stub.calls if call[0] == "markdown" and call[1]
    ]
    assert any("Readiness verdict" in a and "TRACTABLE" in a for a in md_args), (
        f"expected the verdict markdown to render the bucket from a partial dict; got {md_args}"
    )
    # Missing confidence falls back to 0.00.
    assert any("0.00" in a for a in md_args), f"expected confidence default 0.00; got {md_args}"


def test_readiness_verdict_empty_reasoning_renders_no_caption(
    streamlit_stub: _StreamlitStub,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A readiness verdict with empty reasoning renders the bucket/confidence
    markdown but NO caption -- locks the source's ``if r_reasoning:`` guard.
    """
    flow_mod = _load_flow_page(monkeypatch)

    config = _detail_config(tmp_path)
    fake_gh = _FakeGh(pr_number=None, comments=())
    ledger = OperatorOverridesLedger(tmp_path / "ledger" / "overrides.jsonl")

    stage = _mk_stage(
        104,
        readiness_verdict={"bucket": "TRACTABLE", "confidence": 0.7, "reasoning": ""},
        stage_label="factory:accepted",
        group=LabelGroup.INTAKE,
    )

    flow_mod._render_detail_view(stage, config, fake_gh, ledger)

    md_args = [
        str(call[1][0]) for call in streamlit_stub.calls if call[0] == "markdown" and call[1]
    ]
    assert any("Readiness verdict" in a and "TRACTABLE" in a for a in md_args)
    # The `if r_reasoning:` guard means empty reasoning emits NO caption.
    caption_args = [
        str(call[1][0]) for call in streamlit_stub.calls if call[0] == "caption" and call[1]
    ]
    assert "" not in caption_args, (
        f"empty reasoning must not emit a caption (the `if r_reasoning:` guard); got {caption_args}"
    )
