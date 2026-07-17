"""Widget-type dispatch in ``_render_run_panel``.

Covers the Phase 2.0 (L0) addition: the arg-collection loop now picks
``st.text_input`` vs ``st.text_area`` per ``ArgSpec.type``, and surfaces
``st.error`` for unknown types instead of crashing the whole panel.

**Test-framework choice:** Streamlit's in-process ``AppTest`` harness
(``streamlit.testing.v1.AppTest``). Same pattern as
``tests/ui/test_health_pause_resume.py``. Plan §7 D3 forbids Playwright
for this step.

The actual ``subprocess.Popen`` is monkeypatched away so the test never
spawns a real PowerShell window even when run on Windows.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("streamlit")

from streamlit.testing.v1 import AppTest  # noqa: E402

from void_furnace_launcher.catalog import ArgSpec, Catalog, CommandEntry  # noqa: E402

_APP_PATH = (
    Path(__file__).resolve().parent.parent.parent / "src" / "void_furnace_launcher" / "app.py"
)


def _fixture_catalog() -> Catalog:
    """Three entries: text_input, text_area, and (deliberately) bogus type."""
    return Catalog(
        entries=(
            CommandEntry(
                id="entry-text-input",
                icon="🔧",
                title="text_input entry",
                description="single-line",
                command="echo {N}",
                category="Misc",
                arguments=(ArgSpec(name="N", hint="number", type="text_input"),),
                observability="subprocess-output",
            ),
            CommandEntry(
                id="entry-text-area",
                icon="📝",
                title="text_area entry",
                description="multi-line",
                command="echo {body}",
                category="Misc",
                arguments=(ArgSpec(name="body", hint="body text", type="text_area"),),
                observability="subprocess-output",
            ),
            # NOTE: bypass CommandEntry.validate() by constructing via
            # object.__setattr__ on a frozen dataclass instance. We need
            # an ArgSpec whose .type is invalid AFTER construction (the
            # ArgSpec.validate() check would otherwise reject "bogus"
            # before this catalog ever reaches the render path). This
            # simulates a catalog that was loaded before a future
            # widget-type was removed — the running UI must still render
            # gracefully via st.error rather than crash.
            _bogus_entry(),
        )
    )


def _bogus_entry() -> CommandEntry:
    spec = ArgSpec(name="x", hint="x", type="text_input")
    object.__setattr__(spec, "type", "bogus")
    # If a future change adds __slots__ to ArgSpec the bypass would
    # silently no-op and the rest of this test would assert against the
    # default "text_input" — crisp diagnostic > confusing downstream failure.
    assert spec.type == "bogus", "object.__setattr__ bypass failed — ArgSpec hardened?"
    return CommandEntry(
        id="entry-bogus",
        icon="❓",
        title="bogus entry",
        description="unknown widget type",
        command="echo {x}",
        category="Misc",
        arguments=(spec,),
        observability="subprocess-output",
    )


@pytest.fixture
def patched_app(monkeypatch: pytest.MonkeyPatch) -> Catalog:
    """Patch ``catalog.load_catalog`` so the app sees our fixture catalog.

    AppTest's script runner re-execs the app via ``exec(code, fresh_module.__dict__)``,
    which re-runs the ``from void_furnace_launcher.catalog import load_catalog`` line.
    That rebinds the script's local ``load_catalog`` to whatever currently lives at
    ``void_furnace_launcher.catalog.load_catalog`` — so the patch site must be the
    catalog module, not the app module. (Patching ``app.load_catalog`` silently
    no-ops here because the re-import overwrites the patched reference.)

    Also blocks any real ``subprocess.Popen`` for belt-and-suspenders even
    though no test in this file clicks the spawn button.
    """
    catalog = _fixture_catalog()

    import void_furnace_launcher.catalog as catalog_mod

    monkeypatch.setattr(catalog_mod, "load_catalog", lambda _p: catalog)
    monkeypatch.setattr(
        "void_furnace_launcher.runner.subprocess.Popen",
        lambda *a, **kw: None,
    )
    return catalog


def test_run_panel_renders_text_input_widget(patched_app: Catalog) -> None:
    """Entry with type=text_input: panel exposes a text_input widget for the arg."""
    at = AppTest.from_file(str(_APP_PATH), default_timeout=10)
    at.session_state["launcher_run_id"] = "entry-text-input"
    at.run()

    text_input_keys = [w.key for w in at.text_input]
    assert "arg-entry-text-input-N" in text_input_keys, text_input_keys
    text_area_keys = [w.key for w in at.text_area]
    assert "arg-entry-text-input-N" not in text_area_keys, text_area_keys


def test_run_panel_renders_text_area_widget(patched_app: Catalog) -> None:
    """Entry with type=text_area: panel exposes a text_area widget for the arg."""
    at = AppTest.from_file(str(_APP_PATH), default_timeout=10)
    at.session_state["launcher_run_id"] = "entry-text-area"
    at.run()

    text_area_keys = [w.key for w in at.text_area]
    assert "arg-entry-text-area-body" in text_area_keys, text_area_keys
    text_input_keys = [w.key for w in at.text_input]
    assert "arg-entry-text-area-body" not in text_input_keys, text_input_keys


def test_run_panel_unknown_type_renders_st_error(patched_app: Catalog) -> None:
    """Entry with an unknown ArgSpec.type renders st.error and doesn't crash.

    Mirrors the catalog-forward-compat guard: if a future operator
    hand-edits the catalog to use a widget type not yet supported by
    the running UI, the run panel must degrade gracefully (one
    st.error per panel) rather than raise.
    """
    at = AppTest.from_file(str(_APP_PATH), default_timeout=10)
    at.session_state["launcher_run_id"] = "entry-bogus"
    at.run()

    error_texts = [e.value for e in at.error]
    assert any("Unknown widget type" in t for t in error_texts), error_texts
    # And the app didn't raise at all.
    assert not at.exception, at.exception


# ─────────────────────────────────────────────────────────────────────
# Bug #115 (this commit) + bug #114 regression: arg substitution at submit time.
# ─────────────────────────────────────────────────────────────────────


def _ollama_pull_catalog() -> Catalog:
    """One-entry catalog mirroring ``substrate-ollama-pull`` shape.

    Single required text_input arg, no confirm. Matches the catalog entry
    that surfaced the bug (the operator's two empty-MODEL submissions
    against ``wsl -d Ubuntu -u root -- ollama pull {MODEL}`` are in
    ``operator-launcher/.run-history.yaml``).
    """
    return Catalog(
        entries=(
            CommandEntry(
                id="substrate-ollama-pull",
                icon="🦙",
                title="Substrate ollama pull",
                description="ollama pull MODEL",
                command="wsl -d Ubuntu -u root -- ollama pull {MODEL}",
                category="Substrate ops",
                arguments=(ArgSpec(name="MODEL", hint="ollama model tag"),),
                confirm=False,
                keep_open=True,
                observability="substrate-state-change",
            ),
        )
    )


def _iteration_end_catalog() -> Catalog:
    """One-entry catalog mirroring ``iteration-end`` shape (args + confirm:true).

    Co-located with the empty-arg test because both bugs live in the same
    code path: ``_render_run_panel``'s submit / confirm state machine.
    Pre-fix, this entry silently no-op'd after the confirm-checkbox click —
    the form's one-shot ``submitted=True`` was lost across the rerun, so
    the spawn branch was never reached (bug #114).
    """
    return Catalog(
        entries=(
            CommandEntry(
                id="iteration-end",
                icon="🏁",
                title="End iteration",
                description="iteration end ID",
                command="echo {ID}",
                category="Iteration CLI",
                arguments=(ArgSpec(name="ID", hint="iteration_id"),),
                confirm=True,
                keep_open=True,
                observability="health",
            ),
        )
    )


@pytest.fixture
def captured_spawns(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Capture ``subprocess.Popen(argv, ...)`` argvs without actually spawning.

    Each test in this section needs to assert on what argv would have been
    passed to a real PowerShell window — but must not actually spawn one.
    """
    captured: list[list[str]] = []

    def fake_popen(argv: list[str], **_kw: object) -> None:
        captured.append(list(argv))
        return None

    monkeypatch.setattr("void_furnace_launcher.runner.subprocess.Popen", fake_popen)
    # Production spawn_powershell raises RuntimeError when not on Windows.
    # Force the platform check to pass so we exercise the real Popen call site.
    monkeypatch.setattr("void_furnace_launcher.runner.platform.system", lambda: "Windows")
    return captured


def _patch_catalog(monkeypatch: pytest.MonkeyPatch, catalog: Catalog) -> None:
    """Point the app at our fixture catalog instead of the seeded YAML."""
    import void_furnace_launcher.catalog as catalog_mod

    monkeypatch.setattr(catalog_mod, "load_catalog", lambda _p: catalog)


def test_run_panel_substitutes_arg_into_spawned_command(
    monkeypatch: pytest.MonkeyPatch,
    captured_spawns: list[list[str]],
) -> None:
    """The operator's typed arg value MUST be substituted into the command.

    Regression for the substrate-ollama-pull bug. Pre-fix, the form's
    happy-path worked but the empty-arg branch silently spawned an
    empty-substituted command (see test_run_panel_rejects_empty_required_arg
    below). This test guards the happy path so a future refactor doesn't
    accidentally regress substitution itself.
    """
    _patch_catalog(monkeypatch, _ollama_pull_catalog())
    at = AppTest.from_file(str(_APP_PATH), default_timeout=10)
    at.session_state["launcher_run_id"] = "substrate-ollama-pull"
    at.run()

    # Type the model name, then click Spawn.
    at.text_input(key="arg-substrate-ollama-pull-MODEL").set_value("llama3.1:8b")
    submit_key = "FormSubmitter:args-form-substrate-ollama-pull-Spawn PowerShell window"
    next(b for b in at.button if b.key == submit_key).click()
    at.run()

    assert len(captured_spawns) == 1, (
        f"expected exactly one spawn; got {len(captured_spawns)}: {captured_spawns}"
    )
    argv = captured_spawns[0]
    # argv layout: ["powershell.exe", "-NoExit", "-Command", "<banner-wrapped final>"].
    # The banner wrap prepends Write-Host preamble; the underlying command
    # appears at the tail of argv[-1].
    assert argv[0] == "powershell.exe"
    assert argv[-1].endswith("wsl -d Ubuntu -u root -- ollama pull llama3.1:8b"), argv
    # Substitution actually happened — the literal placeholder must not survive.
    assert "{MODEL}" not in argv[-1], argv
    # And the empty-substitution failure mode must not have shipped — the
    # final command must not be the empty-MODEL form the operator saw
    # in .run-history.yaml on 2026-05-29 04:43 + 04:52.
    assert not argv[-1].endswith("ollama pull "), argv


def test_run_panel_rejects_empty_required_arg(
    monkeypatch: pytest.MonkeyPatch,
    captured_spawns: list[list[str]],
) -> None:
    """Empty arg whose ArgSpec.default is also empty MUST not spawn.

    The bug: operator clicks Spawn without typing into MODEL. Pre-fix,
    the launcher silently spawned ``wsl -d Ubuntu -u root -- ollama pull ``
    (empty arg), producing the cryptic ``ollama pull`` cobra error
    ``Error: accepts 1 arg(s), received 0``. Operator reproduced this
    twice in .run-history.yaml before the third attempt happened to
    submit with a populated MODEL.

    Post-fix: empty submission surfaces an ``st.error`` naming the
    missing arg and no spawn fires.
    """
    _patch_catalog(monkeypatch, _ollama_pull_catalog())
    at = AppTest.from_file(str(_APP_PATH), default_timeout=10)
    at.session_state["launcher_run_id"] = "substrate-ollama-pull"
    at.run()

    # Click Spawn WITHOUT setting MODEL — the operator's reproduced
    # failure mode. The default placeholder hint should NOT count as
    # a value here (placeholders are visual-only).
    submit_key = "FormSubmitter:args-form-substrate-ollama-pull-Spawn PowerShell window"
    next(b for b in at.button if b.key == submit_key).click()
    at.run()

    assert captured_spawns == [], f"empty-arg submission should NOT spawn; got: {captured_spawns}"
    error_texts = [e.value for e in at.error]
    assert any("MODEL" in t and "fill in" in t.lower() for t in error_texts), (
        f"expected an error naming MODEL; got: {error_texts}"
    )


def test_run_panel_confirm_plus_arguments_does_not_silent_no_op(
    monkeypatch: pytest.MonkeyPatch,
    captured_spawns: list[list[str]],
) -> None:
    """Regression for bug #114: entries with BOTH arguments AND confirm:true
    must actually spawn after the confirm-checkbox click.

    Pre-fix, ``st.form_submit_button`` returned True only on the first
    rerun (immediately after the Spawn click). The confirm-checkbox
    click triggered ANOTHER rerun on which ``submitted`` was False, so
    the panel returned at the form-submit gate without reaching the
    spawn branch — a silent no-op the operator could not diagnose.

    Post-fix: the submission is persisted in ``session_state[run-submit-state-<id>]``
    and survives the confirm-checkbox rerun, so the spawn fires.
    """
    _patch_catalog(monkeypatch, _iteration_end_catalog())
    at = AppTest.from_file(str(_APP_PATH), default_timeout=10)
    at.session_state["launcher_run_id"] = "iteration-end"
    at.run()

    # Type ID, click Spawn — Spawn click does NOT yet fire the spawn
    # because confirm:true gates on the warning checkbox.
    at.text_input(key="arg-iteration-end-ID").set_value("5")
    submit_key = "FormSubmitter:args-form-iteration-end-Spawn PowerShell window"
    next(b for b in at.button if b.key == submit_key).click()
    at.run()
    assert captured_spawns == [], (
        f"Spawn click before confirm should NOT spawn; got: {captured_spawns}"
    )
    # The destructive-action warning must be visible by now.
    warning_texts = [w.value for w in at.warning]
    assert any("destructive" in t for t in warning_texts), warning_texts

    # Check the 'Yes, I'm sure' checkbox. THIS is the rerun that pre-fix
    # silently no-op'd because form-submit state was lost.
    at.checkbox(key="confirm-iteration-end").check()
    at.run()
    assert len(captured_spawns) == 1, (
        f"After confirm, exactly one spawn must fire; got: {captured_spawns}"
    )
    argv = captured_spawns[0]
    assert argv[-1].endswith("echo 5"), argv
    assert "{ID}" not in argv[-1], argv
