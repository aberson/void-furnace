"""Runner: arg substitution, PowerShell argv assembly, run-history I/O."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from void_furnace_launcher.catalog import ALLOWED_OBSERVABILITY, ArgSpec, CommandEntry
from void_furnace_launcher.runner import (
    OBSERVABILITY_FOOTERS,
    build_powershell_argv,
    prepare_args,
    record_run,
    spawn_powershell,
    substitute_args,
    wrap_with_banner,
)


def test_substitute_args_replaces_placeholders() -> None:
    out = substitute_args("gh issue view {N} -R {repo}", {"N": "42", "repo": "x/y"})
    assert out == "gh issue view 42 -R x/y"


def test_substitute_args_raises_for_missing() -> None:
    with pytest.raises(KeyError, match="missing argument"):
        substitute_args("gh issue view {N}", {})


def test_substitute_args_allows_empty_values() -> None:
    # Empty is allowed; the operator may want to clear the placeholder.
    assert substitute_args("hello {who}", {"who": ""}) == "hello "


def test_substitute_args_no_placeholders_returns_template() -> None:
    assert substitute_args("ls -la", {}) == "ls -la"


def test_build_powershell_argv_with_no_exit() -> None:
    argv = build_powershell_argv("gh issue list", keep_open=True)
    assert argv == ["powershell.exe", "-NoExit", "-Command", "gh issue list"]


def test_build_powershell_argv_without_no_exit() -> None:
    argv = build_powershell_argv("Start-Process http://x", keep_open=False)
    assert argv == ["powershell.exe", "-Command", "Start-Process http://x"]


def test_wrap_with_banner_prepends_write_host_with_id_and_title() -> None:
    wrapped = wrap_with_banner("m-3-bench", "M.3: benchmark triage", "wsl -d Ubuntu -- echo hi")
    prefix = "Write-Host '[m-3-bench] M.3: benchmark triage' -ForegroundColor Cyan; "
    assert wrapped.startswith(prefix)
    assert "(output may buffer until command completes)" in wrapped
    assert wrapped.endswith("wsl -d Ubuntu -- echo hi")


def test_wrap_with_banner_escapes_single_quotes_in_title() -> None:
    # PowerShell single-quoted literal: '' is the escape for a literal '.
    wrapped = wrap_with_banner("id", "it's a test", "echo x")
    # Doubled-single-quote escape lands inside the Write-Host literal.
    assert "it''s a test" in wrapped


def test_wrap_with_banner_preserves_command_verbatim() -> None:
    original = "wsl -d Ubuntu -u root -- bash -lc 'cd /tmp && ls'"
    wrapped = wrap_with_banner("x", "y", original)
    # Original command must appear unchanged at the tail.
    assert wrapped.endswith(original)


def test_record_run_appends_entries(tmp_path: Path) -> None:
    history = tmp_path / "history.yaml"
    record_run("cmd-a", "echo first", {}, history_file=history)
    record_run("cmd-b", "echo second", {"x": "1"}, history_file=history)
    record_run("cmd-a", "echo third", {}, history_file=history)

    # Append-only: three rows land in order, each carrying an ISO ran_at.
    parsed = yaml.safe_load(history.read_text(encoding="utf-8"))
    assert [r["id"] for r in parsed] == ["cmd-a", "cmd-b", "cmd-a"]
    assert all("T" in r["ran_at"] for r in parsed)


def test_record_run_caps_history_at_1000(tmp_path: Path) -> None:
    history = tmp_path / "history.yaml"
    for i in range(1010):
        record_run(f"cmd-{i:04d}", f"echo {i}", {}, history_file=history)
    # Cap is 1000 — the first 10 of the 1010 appended should be evicted.
    parsed = yaml.safe_load(history.read_text(encoding="utf-8"))
    ids = [r["id"] for r in parsed]
    assert len(parsed) == 1000
    assert "cmd-0009" not in ids
    assert "cmd-0010" in ids
    assert "cmd-1009" in ids


# ─────────────────────────────────────────────────────────────────────
# Phase 2.0 (L0): prepare_args — tempfile substitution.
# ─────────────────────────────────────────────────────────────────────


def _entry(**overrides: object) -> CommandEntry:
    defaults: dict[str, object] = {
        "id": "test-cmd",
        "icon": "🔧",
        "title": "Test command",
        "description": "Does a thing",
        "command": "echo hello",
        "category": "Misc",
        # ML3 (#122): default a real classification so spawn_powershell-driven
        # integration tests below exercise a populated banner footer.
        "observability": "subprocess-output",
    }
    defaults.update(overrides)
    return CommandEntry(**defaults)  # type: ignore[arg-type]


def test_prepare_args_no_tempfile_matches_substitute_args() -> None:
    """All-default ArgSpecs: prepare_args is equivalent to substitute_args.

    Backwards-compat invariant — Phase 2.0 must not change behavior for
    any of the 22 existing catalog entries.
    """
    entry = _entry(
        command="gh issue view {N} -R {repo}",
        arguments=(ArgSpec(name="N"), ArgSpec(name="repo")),
    )
    raw = {"N": "42", "repo": "x/y"}
    final, paths = prepare_args(entry, raw)
    assert final == substitute_args(entry.command, raw)
    assert paths == {}


def test_prepare_args_with_tempfile_writes_file_and_substitutes_path() -> None:
    entry = _entry(
        command="gh issue create -F {body_path}",
        arguments=(ArgSpec(name="body_path", type="text_area", to_tempfile=True),),
    )
    body = "# Title\n\nMulti-line body\nwith newlines.\n"
    final, paths = prepare_args(entry, {"body_path": body})
    assert set(paths.keys()) == {"body_path"}
    path = paths["body_path"]
    try:
        assert path.exists()
        assert path.read_text(encoding="utf-8") == body
        # The final command must reference the tempfile path, not the body.
        assert str(path) in final
        assert "Multi-line body" not in final
    finally:
        try:
            path.unlink()
        except OSError:
            pass


def test_prepare_args_mixed_args() -> None:
    """Non-tempfile arg substitutes literally; tempfile arg substitutes path."""
    entry = _entry(
        command="gh issue create --title {title} -F {body_path}",
        arguments=(
            ArgSpec(name="title"),
            ArgSpec(name="body_path", type="text_area", to_tempfile=True),
        ),
    )
    final, paths = prepare_args(entry, {"title": "hello", "body_path": "body!"})
    body_path = paths["body_path"]
    try:
        assert "hello" in final
        assert str(body_path) in final
        # The raw body content must NOT leak into the command string.
        assert "body!" not in final.replace(str(body_path), "")
        assert body_path.read_text(encoding="utf-8") == "body!"
    finally:
        try:
            body_path.unlink()
        except OSError:
            pass


def test_prepare_args_raises_keyerror_for_missing() -> None:
    """Missing arg names raise KeyError — same loud-failure contract as substitute_args."""
    entry = _entry(
        command="echo {N}",
        arguments=(ArgSpec(name="N"),),
    )
    with pytest.raises(KeyError):
        prepare_args(entry, {})


def test_prepare_args_preserves_lf_newlines() -> None:
    """A body with LF newlines must not be CRLF-translated on Windows write."""
    entry = _entry(
        command="echo {body}",
        arguments=(ArgSpec(name="body", type="text_area", to_tempfile=True),),
    )
    body = "line one\nline two\nline three\n"
    final, paths = prepare_args(entry, {"body": body})
    assert final  # silence ruff F841 — final is part of the spawn contract.
    path = paths["body"]
    try:
        raw = path.read_bytes()
        assert b"\r\n" not in raw, f"unexpected CRLF in tempfile: {raw!r}"
        assert raw == body.encode("utf-8")
    finally:
        try:
            path.unlink()
        except OSError:
            pass


# ─────────────────────────────────────────────────────────────────────
# ML3 (#122): observability-footer-per-category appended to wrap_with_banner.
# ─────────────────────────────────────────────────────────────────────


def test_observability_footers_covers_all_allowed_categories() -> None:
    """Producer/consumer alignment: the runner's footer map must have one
    entry per ALLOWED_OBSERVABILITY value (and no extras). The catalog
    module's assertion enforces this at import-time too; this test catches
    the case where someone disables the assertion locally and pushes the
    drift to CI.
    """
    assert set(OBSERVABILITY_FOOTERS.keys()) == set(ALLOWED_OBSERVABILITY)


@pytest.mark.parametrize(
    ("category", "expected_footer"),
    [
        ("flow", "Watch for this tick at http://127.0.0.1:8502/"),
        ("health", "Reflected in Health dashboard at http://127.0.0.1:8502/Health"),
        (
            "filesystem",
            "Output at <known-path>; see Benchmarks page at http://127.0.0.1:8502/Benchmarks",
        ),
        (
            "subprocess-output",
            "Diagnostic — the output above IS the result; no factory state change",
        ),
        (
            "substrate-state-change",
            "Substrate state changed; verify via subsequent state-check button",
        ),
        ("none-by-design", "Fire-and-forget — no observable footprint by design"),
    ],
)
def test_wrap_with_banner_appends_verbatim_footer_per_category(
    category: str, expected_footer: str
) -> None:
    """Each of the 6 categories produces the fixed per-category footer
    line in the spawned PowerShell window. The line lives between the
    main banner and the underlying command — plan §6 D7 prescribes the
    exact strings.
    """
    wrapped = wrap_with_banner("entry-id", "Entry Title", "echo hi", category)
    expected_write_host = f"Write-Host '{expected_footer}' -ForegroundColor DarkCyan;"
    assert expected_write_host in wrapped, (
        f"category {category!r}: expected {expected_write_host!r} in wrapped output, "
        f"got: {wrapped!r}"
    )
    # Footer must be appended BEFORE the underlying command (so the
    # operator sees the routing hint while the command is still loading).
    assert wrapped.endswith("echo hi")
    assert wrapped.index(expected_write_host) < wrapped.index("echo hi")
    # The original banner is still present.
    assert "Write-Host '[entry-id] Entry Title'" in wrapped


def test_wrap_with_banner_omits_footer_for_empty_observability() -> None:
    """Backwards-compat: callers that don't pass an observability (legacy
    tests, ad-hoc direct invocations) get the pre-ML3 banner shape with
    no footer line. Production calls via spawn_powershell always pass a
    real classification because CommandEntry.validate() already gated it.
    """
    wrapped = wrap_with_banner("id", "t", "echo hi")
    for footer in OBSERVABILITY_FOOTERS.values():
        assert footer not in wrapped


def test_wrap_with_banner_omits_footer_for_unknown_observability() -> None:
    """Defensive: passing a stray string (e.g. typo) skips the footer
    rather than KeyErroring mid-spawn. The Python load-time gate is the
    authoritative reject path; this keeps the runner side robust to
    future field additions that have not yet propagated.
    """
    wrapped = wrap_with_banner("id", "t", "echo hi", "not-a-real-category")
    for footer in OBSERVABILITY_FOOTERS.values():
        assert footer not in wrapped


def test_spawn_powershell_threads_observability_footer_into_wrapped_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Integration through the production caller: spawn_powershell pulls
    entry.observability + passes it to wrap_with_banner so the spawned
    PowerShell argv carries the right per-category footer line.

    Per `code-quality.md § "New components require an integration test
    through the production caller"` — the new field on CommandEntry is
    consumed end-to-end via spawn_powershell, not just via the unit
    helper.
    """
    import void_furnace_launcher.runner as runner_mod

    captured: dict[str, list[str]] = {}

    def fake_popen(argv: list[str], **kw: object) -> None:
        captured["argv"] = list(argv)

    monkeypatch.setattr(runner_mod.platform, "system", lambda: "Windows")
    monkeypatch.setattr(runner_mod.subprocess, "Popen", fake_popen)

    entry = _entry(
        id="filesystem-entry",
        command="echo hi",
        observability="filesystem",
    )
    spawn_powershell(entry, {})

    argv = captured["argv"]
    assert argv[0] == "powershell.exe"
    wrapped = argv[-1]
    assert OBSERVABILITY_FOOTERS["filesystem"] in wrapped


def test_spawn_powershell_uses_prepared_tempfile_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end seam: spawn_powershell → prepare_args → argv contains tempfile path.

    Covers the producer-consumer wiring change introduced by L0.
    Mocks platform + Popen so the test runs on any OS without actually spawning.
    """
    import void_furnace_launcher.runner as runner_mod

    captured: dict[str, list[str]] = {}

    def fake_popen(argv: list[str], **kw: object) -> None:
        captured["argv"] = list(argv)

    monkeypatch.setattr(runner_mod.platform, "system", lambda: "Windows")
    monkeypatch.setattr(runner_mod.subprocess, "Popen", fake_popen)

    entry = _entry(
        command="gh issue create -F {body}",
        arguments=(ArgSpec(name="body", type="text_area", to_tempfile=True),),
    )
    body = "integration test body\n"
    final = spawn_powershell(entry, {"body": body})

    # The final command must reference a real tempfile path the spawned PowerShell could read.
    assert "argv" in captured
    argv = captured["argv"]
    assert argv[0] == "powershell.exe"
    # argv layout: ["powershell.exe", "-NoExit", "-Command", "<banner-wrapped final>"]
    # spawn_powershell returns the UNWRAPPED final command for UI echo; the
    # argv carries the banner-wrapped form actually handed to PowerShell.
    assert argv[-1].endswith(final)
    assert argv[-1].startswith("Write-Host '[")
    # Find the tempfile path in the final command and verify it's a real
    # file with the right contents. The substituted path replaces {body}.
    body_path_str = final.removeprefix("gh issue create -F ").strip()
    body_path = Path(body_path_str)
    try:
        assert body_path.exists()
        assert body_path.read_text(encoding="utf-8") == body
    finally:
        try:
            body_path.unlink()
        except OSError:
            pass
