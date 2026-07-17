"""Structural integration test for the Phase 2-late (L3) retro-start catalog entry.

Verifies that the real ``operator-launcher/catalog.yaml`` defines a
``retro-start`` entry that:

* Declares a single ``target_slug`` ``text_input`` argument defaulting to
  ``void_furnace_calc`` (no tempfile backing).
* Carries a ``validate`` regex (``^[a-zA-Z0-9._-]+$``) enforced
  Python-side in ``prepare_args`` BEFORE any substitution, so
  shell-injection payloads are rejected before reaching PowerShell.
* Spawns ``claude`` with ``keep_open=True`` and a banner reminding the
  operator to type ``/target-retro <target_path>`` once the REPL loads.
* Defends against PowerShell injection through ``{target_slug}`` with
  defense-in-depth: Python rejects out-of-shape values (load-bearing),
  PowerShell ``-notmatch`` rejects them again if they ever get through
  (documentation of intent + safety net).

Does NOT invoke ``claude`` or PowerShell — this is a structural test. The
load-bearing assertions are (a) Python-side rejection of injection
payloads via ``prepare_args`` raising ``ValueError`` and (b) the
defense-in-depth regex block being present in the substituted command
for a benign slug; live PowerShell behavior is covered by Phase 2-late
M3 manual UAT.
"""

from __future__ import annotations

import pytest

from void_furnace_launcher.catalog import ArgSpec, default_catalog_path, load_catalog
from void_furnace_launcher.runner import prepare_args

# The regex-validation block the catalog template MUST embed. After
# Python's ``str.format_map`` collapses ``{{``/``}}`` to ``{``/``}`` and
# substitutes ``{target_slug}`` with the operator-supplied value, this
# literal substring must appear in the final command so PowerShell
# rejects anything that isn't a GitHub repo-slug shape.
#
# Note the single ``$`` (not ``\$``): Python's ``format_map`` does NOT
# process backslashes, so the regex literal in the template — written
# with single ``$`` inside single-quoted PowerShell — reaches the final
# command unchanged. The ``\$`` escape exists only inside the
# ``Write-Error`` double-quoted string, where PowerShell would otherwise
# try to interpolate ``$ (got``.
_REGEX_GUARD = "-notmatch '^[a-zA-Z0-9._-]+$'"

# The literal `validate` pattern the catalog entry must declare on the
# `target_slug` arg. Must match `_REGEX_GUARD`'s embedded regex so the
# Python-side and PowerShell-side checks agree on what's a valid slug.
_EXPECTED_VALIDATE_PATTERN = "^[a-zA-Z0-9._-]+$"


# ─────────────────────────────────────────────────────────────────────
# Catalog-level: the entry exists, validates, and has the expected shape.
# ─────────────────────────────────────────────────────────────────────


def test_retro_start_entry_exists_in_seeded_catalog() -> None:
    """The seeded catalog must declare ``retro-start`` with a single
    ``target_slug`` text_input arg defaulting to ``void_furnace_calc``
    and carrying the Python-side ``validate`` regex.
    """
    path = default_catalog_path()
    if not path.exists():
        pytest.skip("seeded catalog not present in this checkout")
    catalog = load_catalog(path)
    entry = catalog.find("retro-start")
    assert entry is not None, "retro-start not found in seeded catalog"
    assert entry.category == "Iterations"
    assert entry.keep_open is True

    arg_names = tuple(a.name for a in entry.arguments)
    assert arg_names == ("target_slug",), f"expected (target_slug,); got {arg_names}"

    (slug_spec,) = entry.arguments
    assert slug_spec.type == "text_input"
    assert slug_spec.default == "void_furnace_calc"
    assert slug_spec.to_tempfile is False
    # Load-bearing: target_slug must carry a Python-side regex guard,
    # because the PowerShell-side `-notmatch` check is bypassable via
    # subexpression injection. Without this field, prepare_args() would
    # happily substitute a malicious payload into the template.
    assert slug_spec.validate_pattern == _EXPECTED_VALIDATE_PATTERN, (
        f"target_slug must declare validate={_EXPECTED_VALIDATE_PATTERN!r}; "
        f"got {slug_spec.validate_pattern!r}"
    )


# ─────────────────────────────────────────────────────────────────────
# Runtime-level: prepare_args substitutes target_slug and keeps the
# regex-validation guard intact in the final command string.
# ─────────────────────────────────────────────────────────────────────


def test_retro_start_prepare_args_with_default_slug() -> None:
    """Round-trip prepare_args on the real catalog entry with the default
    ``void_furnace_calc`` slug. The substituted command must:

    * Produce NO tempfiles (target_slug is plain text, not file-backed).
    * Spawn ``claude`` as the final standalone command.
    * Display the ``/target-retro c:/Users/abero/dev/void_furnace_calc``
      banner via ``Write-Host``.
    * Embed the regex-validation guard so PowerShell rejects out-of-shape
      slugs before doing anything else (defense-in-depth).
    * Substitute ``{target_slug}`` at all 3 sites in the template
      (regex `if`, Write-Error message, Write-Host banner) — guards
      against a refactor accidentally dropping a substitution site.
    * Order the guard before the spawn — guards against a refactor
      accidentally moving `claude` ahead of the safety check.
    """
    path = default_catalog_path()
    if not path.exists():
        pytest.skip("seeded catalog not present in this checkout")
    catalog = load_catalog(path)
    entry = catalog.find("retro-start")
    assert entry is not None

    final_command, tempfile_paths = prepare_args(entry, {"target_slug": "void_furnace_calc"})

    # No tempfile-backed args — target_slug substitutes inline.
    assert tempfile_paths == {}

    # `claude` is the final standalone token — match `\nclaude\n` or
    # `\nclaude` at end-of-string so a stray earlier occurrence cannot
    # masquerade as the spawn line.
    assert final_command.endswith("\nclaude\n") or final_command.endswith("\nclaude"), (
        f"expected `claude` to be the final standalone command; got tail: {final_command[-80:]!r}"
    )

    # Banner text — full literal as it would render after substitution.
    assert "/target-retro c:/Users/abero/dev/void_furnace_calc" in final_command
    assert "Write-Host" in final_command

    # Defense-in-depth: the regex-validation block survives the
    # `{{`/`}}` collapse and is present in the final command exactly as
    # PowerShell will see it. Without this guard, a malicious slug could
    # break out of the double-quoted check expression and run arbitrary
    # PowerShell — see the Python-side rejection tests below for the
    # load-bearing defense.
    assert _REGEX_GUARD in final_command, (
        "regex validation block missing from final command — the operator "
        "could inject PowerShell through target_slug. The template must "
        "include `if (\"{target_slug}\") -notmatch '^[a-zA-Z0-9._-]+$' ...` "
        "with `{{`/`}}` doubled around the if-block braces."
    )

    # Multi-site substitution coverage: {target_slug} appears at 3 sites
    # in the template (regex `if`, Write-Error message, Write-Host
    # banner). If a future edit drops one substitution site, this catches
    # it before the operator does.
    slug_occurrences = final_command.count("void_furnace_calc")
    assert slug_occurrences >= 3, (
        f"expected substituted slug `void_furnace_calc` at >=3 sites in "
        f"final_command (regex check, Write-Error, Write-Host banner); "
        f"found {slug_occurrences}. Full command:\n{final_command}"
    )

    # Ordering: the safety check fires BEFORE any branding output and
    # WAY before `claude`. A refactor that moves `claude` ahead of the
    # guard would break the safety property; this assertion locks
    # ordering in regardless of the surrounding text.
    if_idx = final_command.index("if (")
    write_host_idx = final_command.index("Write-Host")
    # Use rindex on "claude" so a stray earlier mention (none today, but
    # future-proof) wouldn't false-positive.
    claude_idx = final_command.rindex("claude")
    assert if_idx < write_host_idx < claude_idx, (
        f"expected ordering: `if (` < `Write-Host` < `claude`; got "
        f"{if_idx} < {write_host_idx} < {claude_idx}. Full command:\n{final_command}"
    )


def test_retro_start_rejects_shell_injection_python_side() -> None:
    """Load-bearing security test: prepare_args MUST reject a PowerShell
    subexpression-injection payload BEFORE any substitution happens.

    Payload ``a"+(Remove-Item C:\\path -Recurse -Force)+"b`` would,
    if substituted, produce PowerShell that evaluates the destructive
    subexpression FIRST, then concatenates ``"a" + $null + "b"`` =
    ``"ab"`` — which DOES match the regex guard, so the PowerShell-side
    ``if`` body never fires and the spawn proceeds. Damage done.

    Python-side ``re.fullmatch`` against the arg's ``validate_pattern``
    closes this hole: the payload fails to fully match
    ``^[a-zA-Z0-9._-]+$`` (parens and quotes aren't in the character
    class), so prepare_args raises ValueError before any tempfile is
    written, any substitution happens, or any spawn is attempted.
    """
    path = default_catalog_path()
    if not path.exists():
        pytest.skip("seeded catalog not present in this checkout")
    catalog = load_catalog(path)
    entry = catalog.find("retro-start")
    assert entry is not None

    payload = 'a"+(Remove-Item C:\\path -Recurse -Force)+"b'
    with pytest.raises(ValueError) as excinfo:
        prepare_args(entry, {"target_slug": payload})

    msg = str(excinfo.value)
    assert "target_slug" in msg, f"ValueError must name the offending arg; got {msg!r}"
    assert _EXPECTED_VALIDATE_PATTERN in msg, (
        f"ValueError must quote the validate pattern; got {msg!r}"
    )


def test_retro_start_rejects_semicolon_injection_python_side() -> None:
    """Companion to the subexpression-injection test: the classic
    quote-close + command-separator + quote-reopen shape is also
    rejected Python-side by the validate regex. The semicolons, spaces,
    slashes, and double-quotes in the payload all fall outside the
    ``^[a-zA-Z0-9._-]+$`` character class.
    """
    path = default_catalog_path()
    if not path.exists():
        pytest.skip("seeded catalog not present in this checkout")
    catalog = load_catalog(path)
    entry = catalog.find("retro-start")
    assert entry is not None

    payload = 'evil"; rm -rf /; "'
    with pytest.raises(ValueError) as excinfo:
        prepare_args(entry, {"target_slug": payload})

    msg = str(excinfo.value)
    assert "target_slug" in msg, f"ValueError must name the offending arg; got {msg!r}"
    assert _EXPECTED_VALIDATE_PATTERN in msg, (
        f"ValueError must quote the validate pattern; got {msg!r}"
    )


# ─────────────────────────────────────────────────────────────────────
# Catalog schema: ArgSpec.validate_pattern dataclass field shape.
# ─────────────────────────────────────────────────────────────────────


def test_argspec_validate_pattern_field_stored() -> None:
    """Dataclass shape: ArgSpec accepts and retains ``validate_pattern``.

    This is the schema-level analog of the runtime tests above.
    ``test_catalog.py`` covers the broader catalog dataclass; this
    single test pins the new field so the catalog round-trip
    serialization stays honest.
    """
    spec = ArgSpec(name="x", validate_pattern=r"^\d+$")
    assert spec.validate_pattern == r"^\d+$"
    # No exception when the pattern is a valid regex.
    spec.validate()

    # Default is None (no validation enforced).
    default_spec = ArgSpec(name="y")
    assert default_spec.validate_pattern is None
