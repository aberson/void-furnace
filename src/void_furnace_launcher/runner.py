"""Spawn each command in a fresh PowerShell window.

The spawn path opens a separate ``powershell.exe`` window (not a hidden
background process) so the operator can see output, type follow-up
commands, and Ctrl-C / close the window like any other terminal.

``keep_open=True`` passes ``-NoExit`` so the window stays open after
the command finishes. ``keep_open=False`` lets PowerShell exit when the
command returns — appropriate for ``Start-Process http://...`` style
fire-and-forget commands.
"""

from __future__ import annotations

import platform
import re
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from void_furnace_launcher.catalog import ALLOWED_OBSERVABILITY, CommandEntry

CREATE_NEW_CONSOLE = 0x00000010  # win32 flag; defined here so import works on non-Windows.

# ML3 (#122): per-observability-category banner footer line appended to
# every spawned PowerShell window. Plan §6 D7 fixes the wording; keep
# verbatim. Operators read this immediately after the banner so they
# know where the clicked entry's effect will surface (Flow page, Health
# page, filesystem path, the spawned window itself, post-state-check,
# or "intentionally invisible"). The keys mirror
# :data:`void_furnace_launcher.catalog.ALLOWED_OBSERVABILITY`.
OBSERVABILITY_FOOTERS: dict[str, str] = {
    "flow": "Watch for this tick at http://127.0.0.1:8502/",
    "health": "Reflected in Health dashboard at http://127.0.0.1:8502/Health",
    "filesystem": (
        "Output at <known-path>; see Benchmarks page at http://127.0.0.1:8502/Benchmarks"
    ),
    "subprocess-output": ("Diagnostic — the output above IS the result; no factory state change"),
    "substrate-state-change": ("Substrate state changed; verify via subsequent state-check button"),
    "none-by-design": "Fire-and-forget — no observable footprint by design",
}

# Defensive: keep the two sets aligned. If a category lands in
# ALLOWED_OBSERVABILITY without a matching footer, the launcher would
# raise KeyError mid-spawn — surface the mismatch at import-time
# instead so the gate catches it before any operator click.
assert set(OBSERVABILITY_FOOTERS) == set(ALLOWED_OBSERVABILITY), (
    "OBSERVABILITY_FOOTERS keys must equal ALLOWED_OBSERVABILITY; "
    f"got {sorted(OBSERVABILITY_FOOTERS)} vs {sorted(ALLOWED_OBSERVABILITY)}"
)


def substitute_args(template: str, args: dict[str, str]) -> str:
    """Substitute ``{name}`` placeholders with values from ``args``.

    Missing arguments raise ``KeyError``. Empty values are allowed (the
    operator may want a placeholder cleared in some commands).
    """
    try:
        return template.format_map(args)
    except KeyError as e:
        raise KeyError(f"missing argument for placeholder: {e}") from e


def build_powershell_argv(final_command: str, keep_open: bool) -> list[str]:
    """Pure: assemble the argv list. Tested directly; spawn calls this."""
    flags = ["-NoExit", "-Command"] if keep_open else ["-Command"]
    return ["powershell.exe", *flags, final_command]


def wrap_with_banner(
    entry_id: str,
    entry_title: str,
    final_command: str,
    observability: str = "",
) -> str:
    """Prepend a Write-Host banner so operators see immediate click-received feedback.

    Commands routing through ``systemd-run --quiet`` or buffered wsl pipes can
    leave the PowerShell window visually empty for minutes while work proceeds
    underneath. The banner echoes id+title before the command runs so the
    operator knows the click was received and which entry is executing.

    When ``observability`` is one of :data:`ALLOWED_OBSERVABILITY`, an
    additional Write-Host line is appended after the banner (and before
    the underlying command) carrying the per-category footer text from
    :data:`OBSERVABILITY_FOOTERS` (plan §6 D7). Unknown / empty values
    fall back to omitting the footer so test fixtures that construct a
    raw ``wrap_with_banner`` call don't have to know the taxonomy. The
    production call path (``spawn_powershell``) always passes a real
    classification because ``CommandEntry.validate`` already gated it.

    PowerShell single-quoted strings are literals; doubling an embedded single
    quote (``'`` → ``''``) is the escape. Catalog titles routinely contain
    ``:``, ``(``, ``)``, ``+`` -- all literal inside single quotes -- so this
    escape is sufficient for the actual catalog corpus. Non-ASCII characters
    in footer text (e.g. em-dashes per plan §6 D7) pass through fine — Python
    sends UTF-8 bytes via subprocess argv directly to PowerShell, with no
    shell-mangling boundary in the spawn path that would require special
    handling.
    """
    safe_title = entry_title.replace("'", "''")
    safe_id = entry_id.replace("'", "''")
    banner = (
        f"Write-Host '[{safe_id}] {safe_title}' -ForegroundColor Cyan; "
        "Write-Host '(output may buffer until command completes)' -ForegroundColor DarkGray; "
    )
    footer_text = OBSERVABILITY_FOOTERS.get(observability)
    if footer_text is not None:
        safe_footer = footer_text.replace("'", "''")
        banner += f"Write-Host '{safe_footer}' -ForegroundColor DarkCyan; "
    banner += "Write-Host ''; "
    return banner + final_command


def prepare_args(entry: CommandEntry, raw_args: dict[str, str]) -> tuple[str, dict[str, Path]]:
    """Materialize tempfile-backed args, then substitute into the template.

    For each ``ArgSpec`` declared with ``to_tempfile=True``, the value is
    written to a fresh ``tempfile.NamedTemporaryFile`` (UTF-8, ``.md``
    suffix, ``vf-launcher-`` prefix, ``delete=False`` because the spawned
    PowerShell needs to read it after this Python frame exits). The
    tempfile path (as a string) is substituted into the command template
    in place of the raw value; other args substitute as-is. The returned
    map is ``{arg_name: Path}`` for forensics/logging.

    Missing args raise ``KeyError`` — same contract as
    :func:`substitute_args`. The UI happens to pre-populate every spec
    so production hits the happy path; the loud-failure contract is
    preserved here for any caller that bypasses the form (e.g. tests
    or future programmatic callers).

    Cleanup is NOT performed here for the successful path — by design
    (plan §7 D2). The catalog command template owns deletion (e.g. a
    trailing ``Remove-Item`` in the PowerShell payload). If an
    ``OSError`` is raised mid-loop after some tempfiles have already
    been written, those orphans are unlinked best-effort before the
    error propagates (no spawn will follow to consume them).
    """
    # SECURITY: enforce per-arg validate_pattern Python-side BEFORE any
    # tempfile is written or substitution happens. A downstream shell-side
    # regex check (e.g. PowerShell `-notmatch`) is bypassable via
    # subexpression injection — `a"+(Bad-Command)+"b` evaluates the
    # subexpression first, then the concatenated `"a" + $null + "b"` =
    # `"ab"` satisfies the regex. Python-side rejection closes that hole.
    # The downstream shell-side check stays as defense-in-depth and as
    # in-template documentation of intent.
    for spec in entry.arguments:
        if spec.validate_pattern is None:
            continue
        if spec.name not in raw_args:
            raise KeyError(f"missing argument for placeholder: '{spec.name}'")
        raw_value = raw_args[spec.name]
        if re.fullmatch(spec.validate_pattern, raw_value) is None:
            raise ValueError(
                f"argument {spec.name!r} does not match validate pattern "
                f"{spec.validate_pattern!r}: got {raw_value!r}"
            )

    tempfile_paths: dict[str, Path] = {}
    substitute_map: dict[str, str] = {}
    try:
        for spec in entry.arguments:
            value = raw_args[spec.name]
            if spec.to_tempfile:
                # newline="" disables Python's text-mode \n→\r\n translation on
                # Windows. Consumers (e.g. `gh issue create -F`) expect LF; CRLF
                # would corrupt Markdown body bytes silently and per-OS.
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    suffix=".md",
                    prefix="vf-launcher-",
                    delete=False,
                    encoding="utf-8",
                    newline="",
                ) as fh:
                    fh.write(value)
                    path = Path(fh.name)
                tempfile_paths[spec.name] = path
                substitute_map[spec.name] = str(path)
            else:
                substitute_map[spec.name] = value
    except OSError:
        # Best-effort cleanup of any tempfiles we already wrote before re-raising.
        for already_written in tempfile_paths.values():
            try:
                already_written.unlink()
            except OSError:
                pass
        raise
    final_command = substitute_args(entry.command, substitute_map)
    return final_command, tempfile_paths


def spawn_powershell(entry: CommandEntry, args: dict[str, str]) -> str:
    """Validate args, substitute, open a new PowerShell window.

    Returns the final substituted command so the UI can echo what ran.
    Raises ``KeyError`` for missing args (propagated from
    :func:`prepare_args`), ``RuntimeError`` on non-Windows, and
    ``OSError`` from a tempfile-write failure.
    """
    final_command, _ = prepare_args(entry, args)
    wrapped_command = wrap_with_banner(entry.id, entry.title, final_command, entry.observability)
    argv = build_powershell_argv(wrapped_command, entry.keep_open)
    if platform.system() != "Windows":
        raise RuntimeError(
            f"spawn_powershell requires Windows (got {platform.system()!r}); "
            "argv would have been: " + " ".join(repr(a) for a in argv)
        )
    subprocess.Popen(argv, creationflags=CREATE_NEW_CONSOLE)  # noqa: S603
    return final_command


def history_path() -> Path:
    """Sidecar file next to the catalog. Holds last-run timestamps."""
    from void_furnace_launcher.catalog import default_catalog_path

    return default_catalog_path().parent / ".run-history.yaml"


def record_run(
    command_id: str,
    final_command: str,
    args: dict[str, str],
    history_file: Path | None = None,
) -> None:
    """Append a run-history entry. Best-effort; failures are swallowed."""
    target = history_file or history_path()
    entry: dict[str, Any] = {
        "id": command_id,
        "ran_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "command": final_command,
        "args": dict(args),
    }
    try:
        existing: list[dict[str, Any]] = []
        if target.exists():
            raw = target.read_text(encoding="utf-8")
            parsed = yaml.safe_load(raw)
            if isinstance(parsed, list):
                existing = [r for r in parsed if isinstance(r, dict)]
        existing.append(entry)
        # Cap at last 1000 entries — keeps the file tidy while retaining
        # enough history for the vf-launcher-organize dead-entry cross-check
        # (never-run / shipped-phase entries) to have signal to work from.
        existing = existing[-1000:]
        target.write_text(
            yaml.safe_dump(existing, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
    except OSError:
        pass
