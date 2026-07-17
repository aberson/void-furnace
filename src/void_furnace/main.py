"""CLI entrypoint for void_furnace.

Subcommands:
  - tick:      run one tick (Type=oneshot semantics)
  - status:    print current state (open issues, last 5 ticks, today's usd_signal)
  - doctor:    preflight (claude, gh, sqlite, disk-free)
  - iteration start <issue_nums...> [--notes "..."]
  - iteration end <id> [--notes "..."]
  - iteration list
  - iteration current
  - iteration aggregate <id>
  - iteration score <id>
  - iteration report [--id N] [--list]
  - harness checkout <version>
  - harness list
  - harness show <version>
  - forensics <issue> [--iteration N] [--repo OWNER/NAME]
  - replay <pr-number> [--prompt PATH] [--repo OWNER/NAME]
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeGuard

from void_furnace import github as github_module
from void_furnace import harness as harness_module
from void_furnace import iteration_report as iteration_report_module
from void_furnace import labels as labels_module
from void_furnace.autoresearch import cli as autoresearch_cli
from void_furnace.benchmark import cli as benchmark_cli
from void_furnace.config import Config
from void_furnace.cost import CostLedger
from void_furnace.forensics import cmd_forensics
from void_furnace.harness import cli as harness_cli
from void_furnace.iterations import IterationsLedger
from void_furnace.judges import cli as judges_cli
from void_furnace.orchestrator import tick
from void_furnace.replay import cmd_replay
from void_furnace.state import State

logger = logging.getLogger(__name__)

DOCTOR_DISK_MIN_BYTES: int = 100 * 1024 * 1024  # 100 MiB


def _configure_logging() -> None:
    """Configure the root logger once, at CLI entry.

    Stream handler on stdout (so systemd/journald captures), level INFO,
    format `%(message)s` so pre-formatted JSON payloads pass through
    verbatim. Idempotent: if the root logger is already configured (e.g.
    by tests via caplog), we leave it alone.
    """
    root = logging.getLogger()
    if root.handlers:
        return
    handler = logging.StreamHandler(stream=sys.stdout)
    handler.setFormatter(logging.Formatter("%(message)s"))
    root.addHandler(handler)
    root.setLevel(logging.INFO)


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------


def _print_diag(check: str, status: str, **fields: Any) -> None:
    rec = {"check": check, "status": status, **fields}
    print(json.dumps(rec))


def _read_last_n_jsonl(path: Path, n: int) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows[-n:]


# ----------------------------------------------------------------------
# Subcommands
# ----------------------------------------------------------------------


def cmd_tick(_args: argparse.Namespace) -> int:
    config = Config.from_env()
    return tick(config)


def cmd_status(_args: argparse.Namespace) -> int:
    config = Config.from_env()
    config.ensure_dirs()

    out: dict[str, Any] = {}

    # Open issues by label.
    status_labels = (
        labels_module.TRIAGING,
        labels_module.ACCEPTED,
        labels_module.IN_PROGRESS,
        labels_module.NEEDS_REVIEW,
        labels_module.NEEDS_FIX,
        labels_module.NEEDS_HUMAN,
        labels_module.PAUSED,
    )
    issues_by_label: dict[str, list[int]] = {}
    for label in status_labels:
        try:
            issues = github_module.list_issues_by_label(config.target_repo, label)
            nums: list[int] = []
            for i in issues:
                num = i.get("number")
                if isinstance(num, int):
                    nums.append(num)
            issues_by_label[label] = nums
        except Exception as exc:  # noqa: BLE001
            issues_by_label[label] = []
            out.setdefault("warnings", []).append(f"label {label}: {exc}")
    out["issues_by_label"] = issues_by_label

    # Last 5 ticks.
    out["last_ticks"] = _read_last_n_jsonl(config.ticks_path, 5)

    # Today's usd_signal total.
    ledger = CostLedger(config.cost_ledger_path, config.runs_dir, config.daily_budget_usd)
    today = datetime.now(UTC).date()
    out["today_usd_signal"] = ledger.today_total(today)
    out["daily_budget_usd"] = config.daily_budget_usd

    print(json.dumps(out, indent=2, default=str))
    return 0


def cmd_doctor(_args: argparse.Namespace) -> int:
    config = Config.from_env()
    config.ensure_dirs()

    failures = 0

    # 1. claude -p "ok"
    try:
        result = subprocess.run(  # KDD-13
            [config.claude_bin, "-p", "ok"],
            capture_output=True,
            text=True,
            shell=False,
            timeout=30,
        )
        if result.returncode == 0:
            _print_diag("claude", "ok")
        else:
            failures += 1
            _print_diag(
                "claude",
                "fail",
                detail=result.stderr.strip() or "non-zero exit",
                returncode=result.returncode,
            )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        failures += 1
        _print_diag("claude", "fail", detail=str(exc))

    # 2. gh auth status
    try:
        result = subprocess.run(  # KDD-13
            ["gh", "auth", "status"],
            capture_output=True,
            text=True,
            shell=False,
            timeout=15,
        )
        if result.returncode == 0:
            _print_diag("gh", "ok")
        else:
            failures += 1
            _print_diag(
                "gh",
                "fail",
                detail=result.stderr.strip() or "non-zero exit",
                returncode=result.returncode,
            )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        failures += 1
        _print_diag("gh", "fail", detail=str(exc))

    # 3. SQLite open + integrity_check
    try:
        with State(config.db_path) as state:
            row = state.conn.execute("PRAGMA integrity_check").fetchone()
            if row and row[0] == "ok":
                _print_diag("sqlite", "ok")
            else:
                failures += 1
                _print_diag("sqlite", "fail", detail=f"integrity_check: {row}")
    except Exception as exc:  # noqa: BLE001
        failures += 1
        _print_diag("sqlite", "fail", detail=str(exc))

    # 4. Disk-free under state_dir
    try:
        usage = shutil.disk_usage(config.state_dir)
        if usage.free >= DOCTOR_DISK_MIN_BYTES:
            _print_diag("disk", "ok", free_bytes=usage.free)
        else:
            failures += 1
            _print_diag("disk", "fail", free_bytes=usage.free, min_bytes=DOCTOR_DISK_MIN_BYTES)
    except OSError as exc:
        failures += 1
        _print_diag("disk", "fail", detail=str(exc))

    return 0 if failures == 0 else 1


# Governance files whose contents are hashed into `governance_sha`
# at iteration start. Order is LOAD-BEARING: the produced hash is a
# cache key + a substrate fingerprint -- changing the concatenation
# order would silently invalidate every prior hash. Brief specifies
# MISSION -> FACTORY_RULES -> CLAUDE.
_GOVERNANCE_FILES: tuple[str, ...] = (
    "MISSION.md",
    "FACTORY_RULES.md",
    "CLAUDE.md",
)


def _capture_factory_version(repo_root: Path) -> str | None:
    """Resolve the factory clone's HEAD SHA.

    ``git rev-parse HEAD`` against ``repo_root``. Returns the SHA on
    success, ``None`` on any failure (missing git, not-a-repo,
    permission, signal). Logs a WARNING describing the failure so the
    operator can diagnose later.
    """
    try:
        result = subprocess.run(  # KDD-13
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            shell=False,
            timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("iteration_start.factory_version.fail: %s", exc)
        return None
    if result.returncode != 0:
        logger.warning(
            "iteration_start.factory_version.fail rc=%d stderr=%s",
            result.returncode,
            result.stderr.strip(),
        )
        return None
    sha = result.stdout.strip()
    return sha or None


def _capture_target_version(target_repo: str) -> str | None:
    """Resolve the target repo's default-branch HEAD SHA via ``gh api``.

    Single HTTP call -- no clone needed. Returns the SHA on success,
    ``None`` on any failure. Operator may be offline; that's a
    log-and-continue case per the brief.
    """
    try:
        result = subprocess.run(  # KDD-13
            [
                "gh",
                "api",
                f"repos/{target_repo}/commits/HEAD",
                "--jq",
                ".sha",
            ],
            capture_output=True,
            text=True,
            shell=False,
            timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("iteration_start.target_version.fail: %s", exc)
        return None
    if result.returncode != 0:
        logger.warning(
            "iteration_start.target_version.fail rc=%d stderr=%s",
            result.returncode,
            result.stderr.strip(),
        )
        return None
    sha = result.stdout.strip()
    return sha or None


def _capture_governance_sha(target_repo: str) -> str | None:
    """Fetch MISSION / FACTORY_RULES / CLAUDE from ``target_repo`` and
    return ``sha256(MISSION || FACTORY_RULES || CLAUDE)[:12]``.

    Each file is fetched via ``gh api repos/<owner>/<repo>/contents/<path>
    --jq .content`` which returns base64-encoded content; we strip
    whitespace (gh inserts newlines for readability), b64-decode, and
    concatenate the raw bytes in the fixed order documented in
    ``_GOVERNANCE_FILES``.

    Returns the 12-hex digest on success, ``None`` if ANY of the
    three files fails to fetch (we refuse to compute a partial sha
    that would silently mis-identify governance state).
    """
    import base64
    import hashlib

    parts: list[bytes] = []
    for filename in _GOVERNANCE_FILES:
        try:
            result = subprocess.run(  # KDD-13
                [
                    "gh",
                    "api",
                    f"repos/{target_repo}/contents/{filename}",
                    "--jq",
                    ".content",
                ],
                capture_output=True,
                text=True,
                shell=False,
                timeout=30,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
            logger.warning("iteration_start.governance_sha.fail %s: %s", filename, exc)
            return None
        if result.returncode != 0:
            logger.warning(
                "iteration_start.governance_sha.fail %s rc=%d stderr=%s",
                filename,
                result.returncode,
                result.stderr.strip(),
            )
            return None
        b64_content = "".join(result.stdout.split())
        if not b64_content:
            logger.warning("iteration_start.governance_sha.fail %s: empty content", filename)
            return None
        try:
            parts.append(base64.b64decode(b64_content, validate=True))
        except (ValueError, TypeError) as exc:
            logger.warning("iteration_start.governance_sha.fail %s: b64-decode: %s", filename, exc)
            return None
    return hashlib.sha256(b"".join(parts)).hexdigest()[:12]


def cmd_iteration_start(args: argparse.Namespace) -> int:
    config = Config.from_env()
    config.ensure_dirs()

    # Capture versions/governance OUTSIDE the State transaction so a
    # slow `gh api` round-trip doesn't hold a SQLite IMMEDIATE lock.
    # Each helper logs its own WARNING on failure and returns None;
    # iteration creation continues with NULLs (brief: "Do NOT abort
    # iteration start on gh failure").
    factory_version = _capture_factory_version(config.repo_root)
    target_version = _capture_target_version(config.target_repo)
    governance_sha = _capture_governance_sha(config.target_repo)

    # Phase M Step M5: stamp the iteration row with the active
    # harness version so Phase N's autoresearch can attribute outcomes
    # back to a concrete snapshot. Fallback snapshots (CURRENT missing
    # or broken) surface as ``"fallback"`` -- intentional: that string
    # in iteration history is a substrate-misconfiguration signal.
    #
    # Phase M-late ML1 (#124): also stamp ``harness_origin`` on the
    # JSONL ledger row (NOT on the SQLite row -- the SQLite schema
    # already has ``harness_version_id`` per M5 but no origin column;
    # the JSONL row is the audit-trail source-of-truth). The origin
    # comes from the manifest, not the orchestrator: per D1, the
    # manifest field is the single source of truth (manual | backfill
    # | autoresearch | fallback). The ``"manual"`` argument to
    # ``manifest.get(...)`` is the dict-lookup fallback; the real
    # fallback case is upstream when ``harness/CURRENT`` is missing,
    # in which case ``current()`` returns ``_fallback_snapshot()``
    # whose manifest carries ``harness_origin = "fallback"`` -- that
    # propagates through unchanged.
    harness_snapshot = harness_module.current()
    harness_version_id = harness_snapshot.version
    harness_origin = harness_snapshot.manifest.get("harness_origin", "manual")

    with State(config.db_path) as state:
        iteration_id = state.iteration_start(
            list(args.issues),
            args.notes,
            factory_version=factory_version,
            target_version=target_version,
            governance_sha=governance_sha,
            harness_version_id=harness_version_id,
        )
        # Dual-write the iteration.start event to iterations.jsonl +
        # seed the aggregates row. JSONL is canonical; SQLite cache is
        # rebuildable via `IterationsLedger.rebuild_sqlite_from_jsonl`.
        ledger = IterationsLedger(config.iterations_path, state)
        ledger.record_start(
            iteration_id=iteration_id,
            seed_issues=list(args.issues),
            factory_version=factory_version,
            target_version=target_version,
            governance_sha=governance_sha,
            notes=args.notes,
            harness_version_id=harness_version_id,
            harness_origin=harness_origin,
        )
    print(json.dumps({"iteration_id": iteration_id}))
    return 0


def cmd_iteration_end(args: argparse.Namespace) -> int:
    config = Config.from_env()
    config.ensure_dirs()
    with State(config.db_path) as state:
        state.iteration_end(args.iteration_id, args.notes)
        # V2 Phase A Step 2: compute aggregates from the now-final
        # telemetry and dual-write the `iteration.end` event +
        # aggregates row. record_end runs INSIDE the State context so
        # the SQLite UPSERT and the JSONL append are observed
        # consistently by any in-process reader.
        ledger = IterationsLedger(config.iterations_path, state)
        aggregates = ledger.compute_aggregates(
            args.iteration_id,
            config.cost_ledger_path,
            config.ticks_path,
        )
        # Source ended_at explicitly from the just-stamped row so the
        # JSONL `iteration.end` event carries the value persisted in
        # SQLite (I4 §3.1; F1 in iter-2 review). record_end would
        # otherwise fall back to reading the row itself; passing it
        # makes the producer-consumer relationship visible at the
        # call site.
        iter_row = state.iteration_get(args.iteration_id)
        ended_at = iter_row["ended_at"] if iter_row is not None else None
        ledger.record_end(args.iteration_id, aggregates, args.notes, ended_at=ended_at)

        # Phase 1.8 R6: auto-fire retro after aggregate teardown. Catches
        # LocalModelUnavailable internally (writes retro_skipped.md, never
        # raises). Any other failure is observability-only -- the
        # iteration is already sealed from the state-machine's
        # perspective; the retro is best-effort post-mortem.
        #
        # ``VOID_FURNACE_RETRO_AUTO=0`` disables the auto-fire entirely
        # (operator can still rerun manually via the workflow). Used by
        # CLI integration tests that spawn ``iteration end`` in a
        # subprocess but don't have Ollama mocked at the
        # subprocess_runner layer -- without the gate, a real
        # ``ollama run`` invocation on an operator dev-box can hang the
        # test past its timeout.
        if os.environ.get("VOID_FURNACE_RETRO_AUTO", "1") != "0":
            try:
                from void_furnace.workflows import retro as retro_workflow

                retro_workflow.run(config, args.iteration_id, state=state)
            except Exception as exc:  # noqa: BLE001 -- retro is best-effort
                logger.warning(
                    "iteration_end.retro_failed",
                    extra={"iteration_id": args.iteration_id, "error": str(exc)},
                )
    print(json.dumps({"iteration_id": args.iteration_id, "status": "ended"}))
    return 0


def cmd_iteration_list(_args: argparse.Namespace) -> int:
    config = Config.from_env()
    config.ensure_dirs()
    with State(config.db_path) as state:
        rows = state.iteration_list()
    print(json.dumps(rows, indent=2))
    return 0


def cmd_iteration_current(_args: argparse.Namespace) -> int:
    """Print the most recent open iteration (or `null`).

    Exit 0 when an open iteration exists; prints
    ``{iteration_id, started_at, seed_issues}`` on stdout.
    Exit 1 when none; prints ``null`` on stdout. Exit-code semantics
    let shell wrappers branch (``if void_furnace iteration current
    >/dev/null; then ...``) without parsing JSON.
    """
    config = Config.from_env()
    config.ensure_dirs()
    with State(config.db_path) as state:
        row = state.iteration_current()
    if row is None:
        print("null")
        return 1
    out = {
        "iteration_id": row["iteration_id"],
        "started_at": row["started_at"],
        "seed_issues": row["seed_issues"],
    }
    print(json.dumps(out))
    return 0


def _compute_day1_aggregates(state: State, config: Config, iteration_id: int) -> dict[str, Any]:
    """Compute I4 §2-Day-1 aggregates for ``iteration_id`` from existing
    telemetry. Pure read; no persistence.

    Day-1 lossy approximation: ``prs_merged`` / ``prs_opened`` /
    ``escalations_needs_human`` require ``gh`` queries that the
    real Step 2 `IterationsLedger` will own. We surface them as ``0``
    here so the CLI output shape is stable from Day-1; callers that
    need real values should wait for Step 2.

    Returns the dict shape documented in §2-Day-1.
    """
    iteration_row = state.iteration_get(iteration_id)
    if iteration_row is None:
        raise KeyError(iteration_id)

    started_at: str | None = iteration_row.get("started_at")
    ended_at: str | None = iteration_row.get("ended_at")
    wall_clock_s: float | None = None
    if isinstance(started_at, str) and isinstance(ended_at, str):
        try:
            t0 = datetime.fromisoformat(started_at)
            t1 = datetime.fromisoformat(ended_at)
            wall_clock_s = (t1 - t0).total_seconds()
        except ValueError:
            wall_clock_s = None

    total_usd_signal = 0.0
    total_input_tokens = 0
    total_output_tokens = 0
    total_cache_read_tokens = 0
    # Phase M Step M4: per-slot adversarial-critic counters added
    # alongside the legacy ``validator`` key. CLI's ``iteration
    # aggregate`` subcommand surfaces all five so operators can spot
    # split-critic activity inline.
    runs_per_role: dict[str, int] = {
        "triage": 0,
        "coder": 0,
        "validator": 0,
        "validator_primary": 0,
        "validator_adversarial": 0,
    }
    seen_issue_numbers: set[int] = set()

    for row in _read_jsonl(config.cost_ledger_path):
        if not _is_int_eq(row.get("iteration_id"), iteration_id):
            continue
        signal = row.get("usd_signal")
        if isinstance(signal, int | float) and not isinstance(signal, bool):
            total_usd_signal += float(signal)
        in_tok = row.get("input_tokens")
        if _is_plain_int(in_tok):
            total_input_tokens += in_tok
        out_tok = row.get("output_tokens")
        if _is_plain_int(out_tok):
            total_output_tokens += out_tok
        cache_tok = row.get("cache_read_tokens")
        if _is_plain_int(cache_tok):
            total_cache_read_tokens += cache_tok
        role = row.get("role")
        if isinstance(role, str) and role in runs_per_role:
            runs_per_role[role] += 1

    tick_count = 0
    noop_tick_count = 0
    for row in _read_jsonl(config.ticks_path):
        if not _is_int_eq(row.get("iteration_id"), iteration_id):
            continue
        tick_count += 1
        if row.get("action") == "noop":
            noop_tick_count += 1
        issue_num = row.get("issue_number")
        if _is_plain_int(issue_num):
            seen_issue_numbers.add(issue_num)

    # Day-1 SQLite-backed diagnostics.
    #
    # `coder_fix_retries_consumed` — sourced from `fix_attempts` (NOT
    # `role_attempts`). The coder workflow calls
    # `state.increment_fix_attempts(...)` on every coder retry; the
    # `role_attempts` table is written ONLY by triage + validator (see
    # `workflows/{triage,validator}.py`). I4 §2-Day-1 names this field
    # accordingly. The name keeps its "consumed" suffix even though
    # Day-1 reports a global sum -- Step 2's IterationsLedger will
    # narrow this to per-iteration delta.
    #
    # `role_attempt_dlq_hits` — distinct `(issue_number, role)` pairs
    # in `role_attempts` whose count has reached the recovery-sweep
    # case-5 DLQ threshold (>= 2). `list_role_attempts()` already
    # returns one row per composite PK, so a simple per-row count
    # suffices.
    #
    # Both are global sums today (the H2 schema is not iteration-
    # scoped). Step 2's IterationsLedger will refine to per-iteration
    # deltas.
    coder_fix_retries_consumed = 0
    for r in state.list_fix_attempts():
        count = r.get("count", 0)
        if _is_plain_int(count):
            coder_fix_retries_consumed += count

    role_attempt_dlq_hits = sum(
        1
        for r in state.list_role_attempts()
        if _is_plain_int(r.get("count", 0)) and r["count"] >= 2
    )

    return {
        "iteration_id": iteration_id,
        "started_at": started_at,
        "ended_at": ended_at,
        "wall_clock_s": wall_clock_s,
        "issues_processed": len(seen_issue_numbers),
        # Day-1 inline; real value comes from Step 2 IterationsLedger.
        "prs_merged": 0,
        # Day-1 inline; real value comes from Step 2 IterationsLedger.
        "prs_opened": 0,
        # Day-1 inline; real value comes from Step 2 IterationsLedger.
        "escalations_needs_human": 0,
        "total_usd_signal": total_usd_signal,
        "total_input_tokens": total_input_tokens,
        "total_output_tokens": total_output_tokens,
        "total_cache_read_tokens": total_cache_read_tokens,
        "runs_triage": runs_per_role["triage"],
        "runs_coder": runs_per_role["coder"],
        "runs_validator": runs_per_role["validator"],
        "runs_validator_primary": runs_per_role["validator_primary"],
        "runs_validator_adversarial": runs_per_role["validator_adversarial"],
        "coder_fix_retries_consumed": coder_fix_retries_consumed,
        "role_attempt_dlq_hits": role_attempt_dlq_hits,
        "tick_count": tick_count,
        "noop_tick_count": noop_tick_count,
    }


def _is_plain_int(x: Any) -> TypeGuard[int]:
    """`isinstance(True, int)` is True in Python -- accepting `True` as
    1 would silently count hand-corrupted JSONL like ``"iteration_id":
    true`` as ``iteration_id=1``. This is the only Day-1 guard we have
    against junk data on the substrate's existing cost_ledger.jsonl /
    ticks.jsonl.
    """
    return isinstance(x, int) and not isinstance(x, bool)


def _is_int_eq(x: Any, target: int) -> bool:
    """Filter helper: `x` is a non-bool int equal to `target`. Used to
    select rows tagged with a given `iteration_id` while skipping rows
    that pre-date Phase A (no `iteration_id` field) and rejecting
    hand-corrupted truthy junk like ``"iteration_id": true``.
    """
    return _is_plain_int(x) and x == target


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read a JSONL file, tolerating partial trailing lines."""
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                rows.append(obj)
    return rows


def cmd_iteration_aggregate(args: argparse.Namespace) -> int:
    """Print I4-§2-Day-1 aggregates as JSON for ``args.iteration_id``.

    Exit 0 on success; exit non-zero with stderr message on missing id.
    No persistence -- aggregates are recomputed every call. Step 2's
    `IterationsLedger.compute_aggregates` will be the persistent
    equivalent.
    """
    config = Config.from_env()
    config.ensure_dirs()
    with State(config.db_path) as state:
        try:
            aggregates = _compute_day1_aggregates(state, config, args.iteration_id)
        except KeyError:
            print(
                f"error: iteration_id {args.iteration_id} not found",
                file=sys.stderr,
            )
            return 2
    print(json.dumps(aggregates, indent=2))
    return 0


def cmd_iteration_report(args: argparse.Namespace) -> int:
    """Generate a Markdown iteration report and write it to cwd.

    Exit 0 on success; exit 2 on error (iteration not found, etc.).
    """
    config = Config.from_env()
    config.ensure_dirs()
    with State(config.db_path) as state:
        if args.list:
            # Print the selection table and exit; don't write a file.
            print(iteration_report_module.list_iterations_summary(state))
            return 0

        # Resolve iteration_id: --id N or most recent.
        if args.id is not None:
            iteration_id = args.id
        else:
            # Default: most recently started iteration (open or ended).
            rows = state.iteration_list()
            if not rows:
                print("error: no iterations found", file=sys.stderr)
                return 2
            iteration_id = rows[-1]["iteration_id"]  # last = highest id

        # Assemble the report.
        try:
            data = iteration_report_module.assemble(
                state,
                config.cost_ledger_path,
                iteration_id,
                config.target_repo,
                runs_dir=config.runs_dir,
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    # render() and file write are outside the State context manager.
    md = iteration_report_module.render(data)
    out_path = Path.cwd() / f"iteration-report-{iteration_id}.md"
    out_path.write_text(md, encoding="utf-8")
    print(out_path)
    return 0


def _fetch_governance_file_to_temp(
    target_repo: str,
    filename: str,
    dest_dir: Path,
) -> Path | None:
    """Fetch ``filename`` from ``target_repo`` via ``gh api`` and write
    it into ``dest_dir``. Returns the written path, or ``None`` on any
    failure.

    Mirrors the base64-decode + concat pattern used by
    ``_capture_governance_sha``, but lands a single file on disk so
    ``IterationsLedger.compute_score`` can read it via ``Path.read_text``.
    """
    import base64

    try:
        result = subprocess.run(  # KDD-13
            [
                "gh",
                "api",
                f"repos/{target_repo}/contents/{filename}",
                "--jq",
                ".content",
            ],
            capture_output=True,
            text=True,
            shell=False,
            timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("iteration_score.fetch_governance.fail %s: %s", filename, exc)
        return None
    if result.returncode != 0:
        logger.warning(
            "iteration_score.fetch_governance.fail %s rc=%d stderr=%s",
            filename,
            result.returncode,
            result.stderr.strip(),
        )
        return None
    b64_content = "".join(result.stdout.split())
    if not b64_content:
        logger.warning("iteration_score.fetch_governance.fail %s: empty content", filename)
        return None
    try:
        decoded = base64.b64decode(b64_content, validate=True)
    except (ValueError, TypeError) as exc:
        logger.warning("iteration_score.fetch_governance.fail %s: b64-decode: %s", filename, exc)
        return None
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / filename
    dest.write_bytes(decoded)
    return dest


def cmd_iteration_score(args: argparse.Namespace) -> int:
    """Compute + print the V2 Phase A iteration score (JSON).

    Exit codes:
      - 0: gates pass AND ``provisional == False`` (real score)
      - 1: gates pass but ``provisional == True`` (no HI targets, or
        analyzer returned all N/A)
      - 2: any gate failed
      - 3: iteration_id not found

    Fetches the target repo's MISSION.md + CLAUDE.md fresh from the
    iteration window's governance state via ``gh api``. Caller must
    have ``gh`` configured for the target repo; on fetch failure the
    score still computes (with empty governance → analyzer drops HIs
    that depend on CLAUDE correlation).
    """
    config = Config.from_env()
    config.ensure_dirs()

    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        mission_path = _fetch_governance_file_to_temp(config.target_repo, "MISSION.md", tmp_path)
        claude_path = _fetch_governance_file_to_temp(config.target_repo, "CLAUDE.md", tmp_path)

        # Fall back to an empty stub if MISSION is unreachable so
        # compute_score can still emit a score row (analyzer will
        # return an empty dict → provisional=True).
        if mission_path is None:
            mission_path = tmp_path / "MISSION.md"
            mission_path.write_text("", encoding="utf-8")

        with State(config.db_path) as state:
            if state.iteration_get(args.iteration_id) is None:
                print(
                    f"error: iteration_id {args.iteration_id} not found",
                    file=sys.stderr,
                )
                return 3
            ledger = IterationsLedger(config.iterations_path, state)
            try:
                score = ledger.compute_score(
                    args.iteration_id,
                    cost_ledger_path=config.cost_ledger_path,
                    ticks_path=config.ticks_path,
                    target_repo=config.target_repo,
                    mission_path=mission_path,
                    claude_md_path=claude_path,
                )
            except KeyError:
                print(
                    f"error: iteration_id {args.iteration_id} not found",
                    file=sys.stderr,
                )
                return 3

    print(json.dumps(score.to_jsonable(), indent=2))

    if not score.gates_passed:
        return 2
    if score.provisional:
        return 1
    return 0


# ----------------------------------------------------------------------
# Parser
# ----------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="void_furnace")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("tick", help="Run one orchestrator tick").set_defaults(func=cmd_tick)
    sub.add_parser("status", help="Print current state").set_defaults(func=cmd_status)
    sub.add_parser("doctor", help="Run preflight diagnostics").set_defaults(func=cmd_doctor)

    iter_p = sub.add_parser("iteration", help="Iteration ops")
    iter_sub = iter_p.add_subparsers(dest="subcmd", required=True)

    start = iter_sub.add_parser("start", help="Start an iteration")
    start.add_argument("issues", nargs="+", type=int, help="Seed issue numbers")
    start.add_argument("--notes", default=None)
    start.set_defaults(func=cmd_iteration_start)

    end = iter_sub.add_parser("end", help="End an iteration")
    end.add_argument("iteration_id", type=int)
    end.add_argument("--notes", default=None)
    end.set_defaults(func=cmd_iteration_end)

    iter_sub.add_parser("list", help="List iterations").set_defaults(func=cmd_iteration_list)

    iter_sub.add_parser("current", help="Print the open iteration (or null)").set_defaults(
        func=cmd_iteration_current
    )

    agg = iter_sub.add_parser("aggregate", help="Print I4-§2-Day-1 aggregates as JSON")
    agg.add_argument("iteration_id", type=int)
    agg.set_defaults(func=cmd_iteration_aggregate)

    score = iter_sub.add_parser(
        "score", help="Compute + print V2 Phase A iteration score (per-HI + gates + diagnostics)"
    )
    score.add_argument("iteration_id", type=int)
    score.set_defaults(func=cmd_iteration_score)

    report_p = iter_sub.add_parser(
        "report",
        help="Generate a Markdown iteration report and write it to cwd",
    )
    report_p.add_argument(
        "--id",
        type=int,
        default=None,
        dest="id",
        help="Iteration ID to report on (default: most recent)",
    )
    report_p.add_argument(
        "--list",
        action="store_true",
        default=False,
        help="Print a selection table of all iterations instead of generating a report",
    )
    report_p.set_defaults(func=cmd_iteration_report)

    # Phase M Steps M5 + M6:
    # `void_furnace harness {checkout, list, show, create}`.
    harness_cli.register_subparsers(sub)

    # Phase M Step M7:
    # `void_furnace benchmark --role ... --models ... --judges ... --suite ...`
    benchmark_cli.register_subparsers(sub)

    # Phase N Step N8:
    # `void_furnace autoresearch {propose, gate-check, list, show, approve,
    #                              reject, pause, resume, status}`
    autoresearch_cli.register_subparsers(sub)

    # Phase J Step 3:
    # `void_furnace triage-judge run` -- idempotent needs-human triage sweep
    # (classify + persist a verdict per escalation; no routing).
    judges_cli.register_subparsers(sub)

    forensics = sub.add_parser(
        "forensics",
        help="Diagnose a single issue's coder->critic loop progression",
    )
    forensics.add_argument("issue_number", type=int)
    forensics.add_argument("--iteration", type=int, default=None)
    forensics.add_argument(
        "--repo",
        type=str,
        default=None,
        help="Override target repo (default: config.target_repo)",
    )
    forensics.set_defaults(func=cmd_forensics)

    replay = sub.add_parser(
        "replay",
        help="Re-run the critic against a captured PR diff with a modified prompt (offline)",
    )
    replay.add_argument("pr_number", type=int)
    replay.add_argument(
        "--prompt",
        type=str,
        default=None,
        help="Path to new prompt template (default: src/void_furnace/prompts/critic.md)",
    )
    replay.add_argument(
        "--repo",
        type=str,
        default=None,
        help="Override target repo (default: config.target_repo)",
    )
    replay.set_defaults(func=cmd_replay)

    return p


def main(argv: Sequence[str] | None = None) -> int:
    _configure_logging()
    parser = build_parser()
    args = parser.parse_args(argv)
    func = getattr(args, "func", None)
    if func is None:  # pragma: no cover — argparse enforces required=True
        parser.print_help()
        return 2
    rc = func(args)
    return int(rc) if isinstance(rc, int) else 0


if __name__ == "__main__":
    sys.exit(main())
