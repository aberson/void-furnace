"""All-in-one health snapshot for the UI's Health page.

Each surface (GH labels, heartbeat file, systemd, journal, telemetry
JSONL) is independently null-tolerant. A missing journal MUST NOT
break the heartbeat read; a missing state.db MUST NOT break the GH
read. Tests verify each absence path explicitly.

Substrate calls (`systemctl is-active`, `journalctl --grep`) run under
`subprocess.run(shell=False, check=False, timeout=...)`. On Windows
hosts (developer laptops running tests via pytest), these will return
non-zero or raise OSError on the missing binaries; we treat those as
"unavailable" rather than letting the exception bubble.

KDD-13: every subprocess call is `shell=False`.
"""

from __future__ import annotations

import json
import logging
import subprocess
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from void_furnace.config import Config
from void_furnace.labels import NEEDS_HUMAN, PAUSED
from void_furnace_ui.services._gh import GhRunner

logger = logging.getLogger(__name__)

# How far back to search journalctl for an unkillable-subprocess event.
_JOURNAL_LOOKBACK = "24 hours ago"
_SUBPROCESS_TIMEOUT_S: int = 10


@dataclass(frozen=True)
class RedFlags:
    """Snapshot of every "is the factory healthy?" signal.

    Every field is independently nullable / safe-defaulted so a single
    failing substrate call doesn't blank the whole page.
    """

    needs_human_count: int
    paused_count: int
    unkillable_24h_count: int
    timer_active: bool | None
    last_heartbeat_age_s: int | None
    last_heartbeat_payload: dict[str, Any] | None
    last_tick_at: str | None
    usd_signal_today: float


def collect_red_flags(
    config: Config,
    gh_runner: GhRunner,
    *,
    today_utc: date | None = None,
) -> RedFlags:
    """Compose a `RedFlags` snapshot from all available sources.

    `today_utc` is injectable for deterministic cost-ledger tests; in
    production it defaults to `datetime.now(UTC).date()`.

    Every sub-collector is guarded -- exceptions log + fall through to
    the field's safe default. The caller never sees a partial-state
    crash.
    """
    if today_utc is None:
        today_utc = datetime.now(UTC).date()

    needs_human_count, paused_count = _count_escalation_labels(gh_runner, config.target_repo)
    unkillable_24h_count = _count_unkillable_journal_entries()
    timer_active = _systemd_timer_active()
    last_heartbeat_age_s, last_heartbeat_payload = _read_heartbeat(config.heartbeat_path)
    last_tick_at = _read_last_tick_at(config.ticks_path)
    usd_signal_today = _sum_cost_ledger_today(config.cost_ledger_path, today_utc)

    return RedFlags(
        needs_human_count=needs_human_count,
        paused_count=paused_count,
        unkillable_24h_count=unkillable_24h_count,
        timer_active=timer_active,
        last_heartbeat_age_s=last_heartbeat_age_s,
        last_heartbeat_payload=last_heartbeat_payload,
        last_tick_at=last_tick_at,
        usd_signal_today=usd_signal_today,
    )


def _count_escalation_labels(gh_runner: GhRunner, target_repo: str) -> tuple[int, int]:
    """Return `(needs_human_count, paused_count)` from GH. `(0, 0)` on any failure."""
    try:
        issues = gh_runner.list_issues(target_repo)
    except Exception as exc:  # pragma: no cover -- GhRunner catches internally
        logger.warning("red_flags.gh_list_failed", extra={"error": str(exc)})
        return (0, 0)
    needs_human = 0
    paused = 0
    for issue in issues:
        if NEEDS_HUMAN in issue.labels:
            needs_human += 1
        if PAUSED in issue.labels:
            paused += 1
    return (needs_human, paused)


def _count_unkillable_journal_entries() -> int:
    """Count `SubprocessUnkillable` entries in journalctl over the last 24h.

    Returns 0 if `journalctl` is unavailable, errored, or returned no
    matching lines. Each line in journalctl output represents one
    occurrence; we count newline-delimited lines.
    """
    args = [
        "journalctl",
        "-u",
        "void_furnace.service",
        "--since",
        _JOURNAL_LOOKBACK,
        "--grep",
        "SubprocessUnkillable",
        "--no-pager",
        "-o",
        "cat",
    ]
    try:
        result = subprocess.run(
            args,
            capture_output=True,
            text=True,
            shell=False,
            check=False,
            timeout=_SUBPROCESS_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.debug("red_flags.journal_unavailable", extra={"error": str(exc)})
        return 0
    if result.returncode != 0:
        return 0
    return sum(1 for line in result.stdout.splitlines() if line.strip())


def _systemd_timer_active() -> bool | None:
    """Return True/False for timer active/inactive, or None if uncheckable.

    The substrate distinguishes three states the UI cares about: timer
    running, timer known-not-running, and systemctl-unavailable. The
    third case (None) renders a "?" indicator instead of a red dot --
    a Windows-host developer running `pytest` without systemctl
    shouldn't see a false-alarm "timer down" health flag.
    """
    args = ["systemctl", "is-active", "void_furnace.timer"]
    try:
        result = subprocess.run(
            args,
            capture_output=True,
            text=True,
            shell=False,
            check=False,
            timeout=_SUBPROCESS_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.debug("red_flags.systemctl_unavailable", extra={"error": str(exc)})
        return None
    out = result.stdout.strip()
    if out == "active":
        return True
    # `inactive`, `failed`, `unknown`, `activating`, `deactivating`,
    # `not-found` -- all treated as "not active" rather than uncheckable.
    if out in {"inactive", "failed", "unknown", "activating", "deactivating", "not-found"}:
        return False
    # Empty or unrecognized output (systemctl missing, weird state):
    # surface as None so the UI can render an "uncheckable" indicator.
    return None


def _read_heartbeat(path: Path) -> tuple[int | None, dict[str, Any] | None]:
    """Return `(age_seconds, payload_dict)` from `path`, or `(None, None)` on absence/parse error.

    Heartbeat file is written every 30s by the orchestrator's daemon
    thread (H3 Inv 3). Age is computed from the file mtime, not from
    any timestamp inside the payload, so clock-drift between the
    orchestrator process and the UI process doesn't matter.
    """
    if not path.exists():
        return (None, None)
    try:
        st = path.stat()
        age_s = max(0, int(time.time() - st.st_mtime))
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning(
            "red_flags.heartbeat_read_failed",
            extra={"path": str(path), "error": str(exc)},
        )
        return (None, None)
    payload: dict[str, Any] | None
    raw_stripped = raw.strip()
    if not raw_stripped:
        payload = None
    else:
        try:
            parsed = json.loads(raw_stripped)
        except json.JSONDecodeError as exc:
            logger.warning(
                "red_flags.heartbeat_parse_failed",
                extra={"path": str(path), "error": str(exc)},
            )
            payload = None
        else:
            payload = parsed if isinstance(parsed, dict) else None
    return (age_s, payload)


def _read_last_tick_at(path: Path) -> str | None:
    """Return the `ts` field of the most recent row in `ticks.jsonl`, or None.

    The file is append-only, so the last line is the most recent tick.
    A malformed last line is skipped (we scan backwards over up to 100
    lines looking for the first parseable one).
    """
    if not path.exists():
        return None
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        logger.warning(
            "red_flags.ticks_read_failed",
            extra={"path": str(path), "error": str(exc)},
        )
        return None
    for line in reversed(lines[-100:]):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        ts = row.get("ts") if isinstance(row, dict) else None
        if isinstance(ts, str):
            return ts
    return None


def _sum_cost_ledger_today(path: Path, today: date) -> float:
    """Return the sum of `usd_signal` for rows whose `ts` is on `today` (UTC).

    Returns 0.0 if file missing or no rows match. Malformed lines are
    skipped silently (count would be misleading; usd_signal is the
    runaway guard, not an audit ledger).
    """
    if not path.exists():
        return 0.0
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning(
            "red_flags.ledger_read_failed",
            extra={"path": str(path), "error": str(exc)},
        )
        return 0.0
    total = 0.0
    today_iso = today.isoformat()
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        ts = row.get("ts")
        if not isinstance(ts, str) or not ts.startswith(today_iso):
            continue
        usd = row.get("usd_signal")
        if isinstance(usd, int | float):
            total += float(usd)
    return total
