"""Tests for ``scripts/wsl-keepalive.ps1`` and ``scripts/wsl-keepalive-task.xml``
(Phase 1.8 R8a).

These are unit-test-time tripwires. The substrate-level verification
(does the Task Scheduler import accept the XML? does the script actually
keep the distro warm after 5 minutes of idle?) lives in the R8b operator
install step in ``documentation/runbook.md``.

We deliberately do NOT invoke ``schtasks /create`` here — that would
register a real task on the dev machine. Instead we parse the XML and
assert the structural invariants the import will rely on.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PS1 = REPO_ROOT / "scripts" / "wsl-keepalive.ps1"
TASK_XML = REPO_ROOT / "scripts" / "wsl-keepalive-task.xml"

_TASK_NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"

_powershell = shutil.which("powershell.exe") or shutil.which("pwsh")
_skip_no_powershell = pytest.mark.skipif(
    os.name != "nt" or _powershell is None,
    reason="parse check requires Windows PowerShell or pwsh on PATH",
)


def test_wsl_keepalive_ps1_exists() -> None:
    assert PS1.is_file(), f"expected {PS1} to exist"


def test_wsl_keepalive_task_xml_exists() -> None:
    assert TASK_XML.is_file(), f"expected {TASK_XML} to exist"


@_skip_no_powershell
def test_wsl_keepalive_ps1_parses_cleanly() -> None:
    """Use PowerShell's own parser to validate the script's syntax
    without executing it.

    ``powershell.exe -NoExec`` is not a Windows PowerShell 5.1 flag, so
    we drive
    ``[System.Management.Automation.Language.Parser]::ParseFile`` via a
    short ``-Command`` payload. The payload prints the parse error count;
    we assert it's zero.
    """
    assert _powershell is not None  # mypy
    script_path = str(PS1).replace("'", "''")
    cmd = (
        "$tokens = $null; $errors = $null; "
        "[System.Management.Automation.Language.Parser]::ParseFile("
        f"'{script_path}', [ref]$tokens, [ref]$errors) | Out-Null; "
        "if ($errors -and $errors.Count -gt 0) { "
        "  $errors | ForEach-Object { Write-Error $_.Message }; "
        "  exit $errors.Count "
        "} else { exit 0 }"
    )
    result = subprocess.run(
        [_powershell, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", cmd],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"PowerShell parser reported errors:\nstdout=\n{result.stdout}\nstderr=\n{result.stderr}"
    )


def test_wsl_keepalive_task_xml_is_valid_xml() -> None:
    """The XML must parse cleanly and have the structural elements
    ``schtasks /create /xml`` requires.

    Structural assertions:
      - root tag is ``Task`` (in the schtasks namespace)
      - ``Triggers`` child present (at least one trigger)
      - ``Principals`` child present (run context)
      - ``Settings`` child present
      - ``Actions`` child present (at least one action)
      - the placeholder ``__SCRIPT_PATH__`` is present in an
        ``Arguments`` element so the runbook's ``-replace`` step has
        something to substitute.
    """
    tree = ET.parse(TASK_XML)
    root = tree.getroot()

    # ElementTree expands the default xmlns to a Clark-notation prefix.
    assert root.tag == f"{{{_TASK_NS}}}Task", (
        f"root must be Task in the schtasks namespace; got {root.tag}"
    )

    def _child(name: str) -> ET.Element | None:
        return root.find(f"{{{_TASK_NS}}}{name}")

    for required in ("Triggers", "Principals", "Settings", "Actions"):
        assert _child(required) is not None, f"missing required <{required}> child"

    # At least one Action with an Exec/Arguments line carrying the placeholder.
    actions = _child("Actions")
    assert actions is not None  # mypy
    execs = actions.findall(f"{{{_TASK_NS}}}Exec")
    assert len(execs) >= 1, "expected at least one <Exec> action"

    found_placeholder = False
    for exec_node in execs:
        args = exec_node.find(f"{{{_TASK_NS}}}Arguments")
        if args is not None and args.text and "__SCRIPT_PATH__" in args.text:
            found_placeholder = True
            break
    assert found_placeholder, (
        "expected __SCRIPT_PATH__ placeholder in an <Arguments> element "
        "(the runbook install snippet substitutes it before schtasks /create)"
    )

    # Trigger sanity: at least one BootTrigger is the documented launch
    # path (boot-time + restart-on-failure forever).
    triggers = _child("Triggers")
    assert triggers is not None  # mypy
    boot = triggers.find(f"{{{_TASK_NS}}}BootTrigger")
    assert boot is not None, "expected a <BootTrigger> in <Triggers>"

    # Principal sanity: SYSTEM (S-1-5-18) so the task starts at boot
    # without a logged-on user and needs no stored password.
    principals = _child("Principals")
    assert principals is not None  # mypy
    user_ids = [node.text for node in principals.findall(f".//{{{_TASK_NS}}}UserId") if node.text]
    assert "S-1-5-18" in user_ids, (
        f"expected SYSTEM (S-1-5-18) principal; got UserId values: {user_ids}"
    )

    # MultipleInstancesPolicy=IgnoreNew avoids double-spawn on
    # back-to-back triggers (matches the PS1's PID double-start guard).
    settings = _child("Settings")
    assert settings is not None  # mypy
    policy = settings.find(f"{{{_TASK_NS}}}MultipleInstancesPolicy")
    assert policy is not None and policy.text == "IgnoreNew", (
        "expected <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>"
    )
