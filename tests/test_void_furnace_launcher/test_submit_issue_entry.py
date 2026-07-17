"""Structural integration test for the Phase 2.1 (L1) submit-issue catalog entry.

Verifies that the real ``operator-launcher/catalog.yaml`` defines a
``submit-issue-target`` entry whose ``prepare_args`` output writes two
tempfiles (title + body) and produces a PowerShell command that calls
``gh issue create --repo aberson/void_furnace_calc --label factory:triaging``
with both tempfile paths substituted and a trailing ``Remove-Item`` cleanup.

Does NOT invoke ``gh`` — this is a structural test.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from void_furnace_launcher.catalog import CommandEntry, default_catalog_path, load_catalog
from void_furnace_launcher.runner import prepare_args


def _expected_command_from_template(entry: CommandEntry, title_path: Path, body_path: Path) -> str:
    """Build the expected final command independently of ``str.format_map``.

    Mirrors :pyfunc:`str.format_map` semantics by hand:

    * Collapse the catalog template's escaped braces (``{{`` → ``{``,
      ``}}`` → ``}``). The submit-issue template uses doubled braces for
      literal PowerShell ``if`` / ``try`` / ``finally`` blocks so they
      survive ``format_map`` as literal characters.
    * Substitute the two declared placeholders with their tempfile paths.

    A divergence between this and ``prepare_args`` output means
    ``prepare_args`` mutated something it should not have — the
    load-bearing invariant the tests guard.
    """
    return (
        entry.command.replace("{{", "\x00OPEN\x00")
        .replace("}}", "\x00CLOSE\x00")
        .replace("{title_file}", str(title_path))
        .replace("{body_file}", str(body_path))
        .replace("\x00OPEN\x00", "{")
        .replace("\x00CLOSE\x00", "}")
    )


# ─────────────────────────────────────────────────────────────────────
# Catalog-level: the entry exists, validates, and has the expected shape.
# ─────────────────────────────────────────────────────────────────────


def test_submit_issue_target_entry_exists_in_seeded_catalog() -> None:
    """The seeded catalog must declare ``submit-issue-target`` with two
    tempfile-backed args (title_file: text_input, body_file: text_area).
    """
    path = default_catalog_path()
    if not path.exists():
        pytest.skip("seeded catalog not present in this checkout")
    catalog = load_catalog(path)
    entry = catalog.find("submit-issue-target")
    assert entry is not None, "submit-issue-target not found in seeded catalog"
    assert entry.category == "Run factory"

    arg_names = tuple(a.name for a in entry.arguments)
    assert arg_names == ("title_file", "body_file"), (
        f"expected (title_file, body_file); got {arg_names}"
    )

    title_spec, body_spec = entry.arguments
    assert title_spec.type == "text_input"
    assert title_spec.to_tempfile is True
    assert body_spec.type == "text_area"
    assert body_spec.to_tempfile is True

    # Command template must reference both placeholders + cleanup + gh invocation.
    assert "{title_file}" in entry.command
    assert "{body_file}" in entry.command
    assert "gh issue create" in entry.command
    assert "--repo aberson/void_furnace_calc" in entry.command
    assert "--label factory:triaging" in entry.command
    assert "Remove-Item" in entry.command


# ─────────────────────────────────────────────────────────────────────
# Runtime-level: prepare_args writes tempfiles + substitutes paths.
# ─────────────────────────────────────────────────────────────────────


def test_submit_issue_target_prepare_args_produces_well_formed_command() -> None:
    """Round-trip prepare_args on the real catalog entry: both args land
    in tempfiles with the exact bytes given; the substituted command
    equals the entry's template with only the two ``{title_file}`` /
    ``{body_file}`` placeholders replaced by the tempfile paths.

    Equality (rather than substring assertions) proves that ``prepare_args``
    substituted *only* the declared placeholders and left every other
    character of the template — including the literal text of the body —
    untouched. The body bytes therefore cannot leak into the command
    string by construction.
    """
    path = default_catalog_path()
    if not path.exists():
        pytest.skip("seeded catalog not present in this checkout")
    catalog = load_catalog(path)
    entry = catalog.find("submit-issue-target")
    assert entry is not None

    title = "Test from launcher"
    body = "hello\nworld\n"
    raw_args = {"title_file": title, "body_file": body}

    final_command, tempfile_paths = prepare_args(entry, raw_args)

    title_path: Path | None = None
    body_path: Path | None = None
    try:
        # Both args produced tempfiles.
        assert set(tempfile_paths.keys()) == {"title_file", "body_file"}
        title_path = tempfile_paths["title_file"]
        body_path = tempfile_paths["body_file"]

        # Both tempfiles exist on disk.
        assert title_path.exists(), f"title tempfile missing: {title_path}"
        assert body_path.exists(), f"body tempfile missing: {body_path}"

        # Bytes-level fidelity: no CRLF translation, no trim, no transform.
        assert title_path.read_bytes() == title.encode("utf-8")
        assert body_path.read_bytes() == body.encode("utf-8")

        # Strong assertion: final_command equals an independently-built
        # expected string. Any mutation beyond the two declared placeholders
        # (including accidental leakage of raw body bytes) would diverge.
        expected = _expected_command_from_template(entry, title_path, body_path)
        assert final_command == expected, (
            "final_command diverged from template-with-paths; "
            "prepare_args mutated something beyond the declared placeholders"
        )

        # Belt-and-suspenders structural checks — the command shape callers
        # actually depend on. These still hold after the equality check above.
        assert "gh issue create" in final_command
        assert "--repo aberson/void_furnace_calc" in final_command
        assert "--label factory:triaging" in final_command
        assert str(title_path) in final_command
        assert str(body_path) in final_command
        assert "Remove-Item" in final_command
    finally:
        for p in (title_path, body_path):
            if p is not None:
                try:
                    p.unlink()
                except OSError:
                    pass


def test_submit_issue_target_title_uses_utf8_read_not_cp1252_default() -> None:
    """Regression guard for bug #91: title-tempfile must be read as UTF-8.

    ``Get-Content -Raw`` (and ``Get-Content`` without ``-Encoding``) defaults
    to the system codepage on Windows PowerShell 5.1 — cp1252 on US Windows.
    The Python side writes the title tempfile as UTF-8, so the cp1252 default
    mojibakes any non-ASCII bytes (em-dash, section-sign, etc.) before they
    reach ``gh issue create --title``. Documented in
    ``dev/.claude/rules/windows-shell.md`` § PowerShell text I/O.

    This test codifies the invariant that the catalog template must use the
    unambiguous .NET UTF-8 read form, so a future edit that re-introduces
    the cp1252-defaulting ``Get-Content -Raw`` pattern fails CI rather than
    silently shipping a title-encoding regression.
    """
    path = default_catalog_path()
    if not path.exists():
        pytest.skip("seeded catalog not present in this checkout")
    catalog = load_catalog(path)
    entry = catalog.find("submit-issue-target")
    assert entry is not None

    # The unambiguous UTF-8-without-BOM .NET form must read the {title_file}
    # placeholder specifically. This single assertion subsumes both directions
    # of the invariant: if the .NET ReadAllText form points at {title_file},
    # the cp1252-defaulting Get-Content -Raw cannot also be reading it.
    assert '[System.IO.File]::ReadAllText("{title_file}"' in entry.command, (
        "submit-issue-target template does not read {title_file} via "
        "[System.IO.File]::ReadAllText. Get-Content -Raw (the previous form) "
        "defaults to cp1252 on US Windows PowerShell 5.1 and mojibakes "
        "non-ASCII titles before they reach `gh`. Use the .NET form with "
        "UTF8Encoding. See bug #91."
    )


def test_submit_issue_target_body_with_powershell_specials_stays_in_tempfile() -> None:
    """A body containing PowerShell-special characters ($, `, ") must
    remain confined to the tempfile, never substituted into the command
    string. This is the load-bearing reason for to_tempfile=True: shell
    quoting risk gets eliminated by routing the bytes through a file.

    Asserts ``final_command == template-with-paths-substituted`` — equality
    subsumes ``body not in final_command`` (the only place ``{title_file}``
    and ``{body_file}`` placeholders appeared in the template was their two
    declared sites; ``prepare_args`` replaces those with paths and changes
    nothing else, so the raw body bytes provably cannot appear).
    """
    path = default_catalog_path()
    if not path.exists():
        pytest.skip("seeded catalog not present in this checkout")
    catalog = load_catalog(path)
    entry = catalog.find("submit-issue-target")
    assert entry is not None

    title = "Edge title"
    body = (
        'Body with $vars, `backticks`, and "double-quotes", '
        "and a --label evil flag, plus a newline\n"
    )
    final_command, tempfile_paths = prepare_args(entry, {"title_file": title, "body_file": body})

    title_path = tempfile_paths.get("title_file")
    body_path = tempfile_paths.get("body_file")
    try:
        assert title_path is not None
        assert body_path is not None
        # Body bytes are intact on disk.
        assert body_path.read_bytes() == body.encode("utf-8")

        # Strong assertion: final_command equals an independently-built
        # expected string (template with `{{`/`}}` collapsed + paths
        # substituted). Proves the dangerous body bytes ($vars, `backticks`,
        # "quotes", --label evil) cannot have leaked anywhere.
        expected = _expected_command_from_template(entry, title_path, body_path)
        assert final_command == expected, (
            "final_command diverged from template-with-paths; "
            "shell-special body bytes may have leaked into the command string"
        )
    finally:
        for p in (title_path, body_path):
            if p is not None:
                try:
                    p.unlink()
                except OSError:
                    pass
