"""Orchestrator tick loop.

Tick lifecycle (KDD-9):
1. Acquire `lock_dir/tick.pid` exclusive non-blocking. If held -> exit 0
   with "already-running, skipping".
2. Run recovery sweep (4 enumerated cases).
3. Check `factory:paused` label -> exit 0.
4. Check daily `usd_signal` budget -> if exceeded, set `factory:paused`,
   exit 0.
5. Pick ONE action by priority: auto-merge > fix-pr > validate > implement > triage.
6. R4 ceiling check (fix-pr only): cost / time / convergence. ANY trip
   escalates to ``factory:needs-human`` BEFORE dispatching the coder.
7. Dispatch to corresponding workflow (stubs for Step 1.1; filled by 1.2-1.6).
8. Catch `SubprocessUnkillable` -> set `factory:needs-human`, log
   structured error, release locks, exit 0 (NOT a crash).
9. Release lockfile; emit one row to `ticks.jsonl`.
"""

from __future__ import annotations

import difflib
import json
import logging
import os
import re
import threading
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from types import ModuleType
from typing import Any, Final

from ulid import ULID

from void_furnace import github as github_module
from void_furnace import harness as harness_module
from void_furnace import labels, recovery
from void_furnace.autoresearch import lock as autoresearch_lock
from void_furnace.config import Config
from void_furnace.cost import CostLedger
from void_furnace.policy import (
    CONVERGENCE_MIN_DELTA_LINES,
    PER_ISSUE_COST_CEILING_USD,
    PER_ISSUE_TIME_CEILING_S,
)
from void_furnace.readiness.gate import (
    _ESCALATE_BUCKETS,
    readiness_gate_enabled,
    spec_hash,
    spec_text_from_issue,
)
from void_furnace.state import State
from void_furnace.subprocess_runner import SubprocessUnkillable

logger = logging.getLogger(__name__)


# H3 Invariant 3: heartbeat interval. The canonical path lives on
# `Config.heartbeat_path` (alongside `Config.lockfile_path`); operator
# tooling (`_dashboard.sh`) reads the file location directly off the
# documented substrate layout. Tests use `config.heartbeat_path` so the
# VF_LOCK_DIR override picks up the right tmp dir automatically.
HEARTBEAT_INTERVAL_S = 30.0


class AlreadyRunning(RuntimeError):
    """Lockfile is held by another tick."""


@dataclass(frozen=True)
class Action:
    # "auto-merge" | "fix-pr" | "validate" | "readiness" | "implement" | "triage"
    #
    # "readiness" (Phase RG Step 3) is the feasibility-reject intake gate: it
    # runs BEFORE "implement" on a factory:accepted issue whose current spec
    # has no recorded readiness verdict, escalating the infeasible ones to
    # needs-human so the coder never burns attempts on them. It dispatches no
    # coder and makes no model call.
    kind: str
    issue_number: int | None
    pr_number: int | None


# ----------------------------------------------------------------------
# Lockfile
# ----------------------------------------------------------------------


def _platform_lock_acquire(path: Path) -> int:
    """Acquire an exclusive non-blocking lock on `path`. Returns the file descriptor.

    Cross-platform: uses fcntl on POSIX, msvcrt on Windows. On contention,
    raises AlreadyRunning.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        if os.name == "nt":
            import msvcrt  # type: ignore[import-not-found, unused-ignore]  # msvcrt is Windows-only; not present on POSIX

            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined, unused-ignore]  # msvcrt.locking/LK_* are Windows-only; absent under POSIX mypy
            except OSError as exc:
                os.close(fd)
                raise AlreadyRunning(str(path)) from exc
        else:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # type: ignore[attr-defined, unused-ignore]  # fcntl is POSIX-only; not on Windows
            except (BlockingIOError, OSError) as exc:
                os.close(fd)
                raise AlreadyRunning(str(path)) from exc
        # Write our pid for ops visibility.
        try:
            os.ftruncate(fd, 0)
            os.write(fd, str(os.getpid()).encode("ascii"))
        except OSError:
            pass
        return fd
    except AlreadyRunning:
        raise


def _platform_lock_release(fd: int, path: Path) -> None:
    try:
        if os.name == "nt":
            import msvcrt  # type: ignore[import-not-found, unused-ignore]  # msvcrt is Windows-only; not present on POSIX

            try:
                os.lseek(fd, 0, 0)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined, unused-ignore]  # msvcrt.locking/LK_* are Windows-only; absent under POSIX mypy
            except OSError:
                pass
        else:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_UN)  # type: ignore[attr-defined, unused-ignore]  # fcntl is POSIX-only; not on Windows
            except OSError:
                pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


@contextmanager
def _tick_lockfile(path: Path) -> Iterator[None]:
    fd = _platform_lock_acquire(path)
    try:
        yield
    finally:
        _platform_lock_release(fd, path)


# ----------------------------------------------------------------------
# Heartbeat (H3 Invariant 3)
# ----------------------------------------------------------------------


class _Heartbeat:
    """Daemon thread that periodically rewrites a small JSON file.

    Best-effort by contract: an `OSError` on the write logs WARNING
    (`orchestrator.heartbeat_write_failed`) and the thread keeps
    sleeping to its next interval. The tick is NEVER aborted on
    heartbeat failure -- this is pure observability, not control flow.

    daemon=True is non-negotiable: the heartbeat thread MUST NOT block
    process exit if the main tick exits unexpectedly (e.g. an unhandled
    exception escapes `_tick_inner`). A test asserts this attribute.
    """

    def __init__(
        self,
        path: Path,
        *,
        action: str,
        run_id: str | None = None,
        interval_s: float = HEARTBEAT_INTERVAL_S,
    ) -> None:
        self._path = path
        self._action = action
        self._run_id = run_id
        self._interval_s = interval_s
        self._stop_event = threading.Event()
        self._thread = threading.Thread(
            target=self._run,
            name=f"vf-heartbeat-{action}",
            daemon=True,
        )

    @property
    def thread(self) -> threading.Thread:
        return self._thread

    def _write_once(self) -> None:
        payload = {
            "ts": datetime.now(UTC).isoformat(),
            "pid": os.getpid(),
            "action": self._action,
        }
        if self._run_id is not None:
            payload["run_id"] = self._run_id
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            # Atomic-ish replace: write then rename so a reader never
            # sees a half-written file.
            tmp = self._path.with_suffix(self._path.suffix + ".tmp")
            tmp.write_text(json.dumps(payload) + "\n", encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as exc:
            logger.warning(
                "orchestrator.heartbeat_write_failed",
                extra={"path": str(self._path), "error": str(exc)},
            )

    def _run(self) -> None:
        # Write immediately so observers see the heartbeat update on
        # the first interval boundary, not after a 30s delay.
        self._write_once()
        while not self._stop_event.wait(self._interval_s):
            self._write_once()

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout_s: float = 1.0) -> None:
        """Signal the thread to stop and wait up to `timeout_s` for join.

        Idempotent: safe to call multiple times. If the join times out
        the thread is still daemon=True so it does not block exit.
        """
        self._stop_event.set()
        if self._thread.is_alive():
            self._thread.join(timeout=timeout_s)


@contextmanager
def _heartbeat(
    config: Config,
    *,
    action: str,
    run_id: str | None = None,
    interval_s: float = HEARTBEAT_INTERVAL_S,
) -> Iterator[_Heartbeat]:
    """Start a heartbeat thread for the duration of the with-block.

    On exit (success OR exception) the thread is signaled to stop and
    joined with a 1s timeout. SubprocessUnkillable propagation through
    this finally clause is the design intent -- the heartbeat thread
    must be stopped BEFORE the orchestrator's structured-error log and
    label flip run.
    """
    hb = _Heartbeat(
        config.heartbeat_path,
        action=action,
        run_id=run_id,
        interval_s=interval_s,
    )
    try:
        # Defensive: keep `start()` inside the try so a (theoretical)
        # exception there still triggers `stop()` -- thread.start() is
        # practically infallible, but the cost of the guard is zero.
        hb.start()
        yield hb
    finally:
        hb.stop()


# ----------------------------------------------------------------------
# Telemetry
# ----------------------------------------------------------------------


def _emit_tick_row(
    config: Config,
    action: str,
    decision: str,
    issue_number: int | None,
    run_id: str | None,
    duration_ms: int,
    iteration_id: int | None = None,
    auto_merge_outcome: str | None = None,
    harness_version_id: str | None = None,
) -> None:
    config.ticks_path.parent.mkdir(parents=True, exist_ok=True)
    row: dict[str, Any] = {
        "ts": datetime.now(UTC).isoformat(),
        "action": action,
        "decision": decision,
        "duration_ms": duration_ms,
    }
    if issue_number is not None:
        row["issue_number"] = issue_number
    if run_id is not None:
        row["run_id"] = run_id
    # V2 Phase A: stamp every tick with the open iteration_id (if any).
    # Field is OMITTED when no iteration is open -- same convention as
    # `cost.py`'s JSONL row and the `issue_number` / `run_id` fields
    # above. Consumers treat the absent field as "no iteration".
    if iteration_id is not None:
        row["iteration_id"] = int(iteration_id)
    # When the dispatched action was auto-merge, stamp the workflow's
    # outcome literal so downstream consumers (harness compare's
    # pr_merged extractor) can distinguish MERGED from
    # ALREADY_MERGED_NOOP / CI_PENDING_NOOP / REVERTED_TO_NEEDS_FIX /
    # MERGE_FAIL without re-deriving from secondary signals. Omitted on
    # all other action kinds to keep the row shape minimal.
    if auto_merge_outcome is not None:
        row["auto_merge_outcome"] = auto_merge_outcome
    # Phase M-late ML1 (#124): stamp the active harness version on
    # every tick (including noops) so soak forensics can attribute any
    # tick to a concrete harness snapshot. Field is omitted only when
    # the caller couldn't resolve the snapshot (e.g. the
    # already-running noop path before lockfile-context setup) -- match
    # the same "absent means unknown" convention used by ``issue_number``
    # / ``run_id`` above.
    if harness_version_id is not None:
        row["harness_version_id"] = harness_version_id
    with config.ticks_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


def _resolve_harness_version_id() -> str | None:
    """Return ``harness_module.current().version`` -- never raise.

    Phase M-late ML1 (#124): wraps the harness lookup so a freak
    failure (e.g. ``harness_root()`` raising on a missing ``$VF_BASE``
    in some pathological test env) never crashes a tick. On any
    exception, return ``None``; ``_emit_tick_row`` then OMITS the
    ``harness_version_id`` field on that row, matching the convention
    used for ``issue_number`` / ``run_id``. Production paths go through
    ``current()`` which itself returns a ``"fallback"`` snapshot when
    ``harness/CURRENT`` is missing -- so the ``None`` return is the
    last-resort guard only.
    """
    try:
        return harness_module.current().version
    except Exception as exc:  # noqa: BLE001 -- telemetry must never crash the tick
        logger.warning(
            "orchestrator.harness_version_lookup_failed",
            extra={"error": str(exc)},
        )
        return None


def _emit_event(event: str, **fields: Any) -> None:
    """Emit a single-line JSON event through the standard logger.

    Routes through `logging` so journald/systemd or any LogHandler the
    CLI bootstrap configures captures it; the CLI configures the root
    logger with `format='%(message)s'` so payloads pass through verbatim.
    """
    record = {"event": event, **fields}
    logger.info(json.dumps(record))


# ----------------------------------------------------------------------
# Action picker
# ----------------------------------------------------------------------


def _is_factory_paused(gh: ModuleType, repos: list[str]) -> bool:
    for repo in repos:
        try:
            issues = gh.list_issues_by_label(repo, labels.PAUSED)
        except Exception:  # noqa: BLE001 — log & continue
            logger.warning("orchestrator.paused_check_failed", extra={"repo": repo})
            continue
        if issues:
            return True
    return False


def _ensure_paused_anchor(gh: ModuleType, target_repo: str) -> int | None:
    """Find any open issue to attach `factory:paused` to. Returns issue#.

    For V1 we attach to the *first* triage/in-progress/needs-review issue
    we can find; if none exists, we no-op (paused has no anchor target,
    operator notices via tick log).
    """
    for label in (
        labels.IN_PROGRESS,
        labels.NEEDS_REVIEW,
        labels.TRIAGING,
        labels.ACCEPTED,
    ):
        try:
            issues = gh.list_issues_by_label(target_repo, label)
        except Exception:  # noqa: BLE001
            continue
        for issue in issues:
            num = issue.get("number")
            if isinstance(num, int):
                return num
    return None


def _issue_has_needs_human(gh: ModuleType, repo: str, issue_num: int) -> bool:
    """Return True iff the issue carries ``factory:needs-human``.

    Used by ``_pick_next_action`` to drop PRs whose linked issue has
    already been escalated (bug #51). The recovery sweep adds
    ``factory:needs-human`` when fix-budget / role-attempt caps are hit
    but does not (always) remove competing PR labels in the same
    transaction; the picker must honor the escalation marker
    independently so the orchestrator never re-dispatches an orphaned
    PR. Defensive: on any ``gh`` failure we return ``False`` so a
    transient outage does not block legitimate work; the next tick
    re-checks.
    """
    try:
        issue = gh.get_issue(repo, issue_num)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "orchestrator.needs_human_check_failed",
            extra={"issue_number": issue_num, "error": str(exc)},
        )
        return False
    issue_labels = issue.get("labels") or []
    for lbl in issue_labels:
        if isinstance(lbl, dict) and lbl.get("name") == labels.NEEDS_HUMAN:
            return True
        if isinstance(lbl, str) and lbl == labels.NEEDS_HUMAN:
            return True
    return False


def _first_eligible_pr(
    gh: ModuleType,
    target_repo: str,
    candidates: list[dict[str, Any]],
) -> tuple[int, int | None] | None:
    """Return the first ``(pr_number, issue_number)`` whose linked issue is not escalated.

    From a list of PR dicts (``number`` + ``closingIssuesReferences``),
    pick the first whose linked issue does NOT carry
    ``factory:needs-human``. Returns ``None`` when every candidate is
    filtered out by the escalation marker.

    Bug #51 helper for the picker's auto-merge / fix-pr / validate
    branches. ``issue_number`` is ``None`` when the PR has no
    ``closingIssuesReferences`` entry; we then return the PR as
    eligible (no link, no way to check escalation).
    """
    for pr in candidates:
        if not isinstance(pr, dict):
            continue
        pr_num = pr.get("number")
        if not isinstance(pr_num, int):
            continue
        issue_num: int | None = None
        refs = pr.get("closingIssuesReferences") or []
        if isinstance(refs, list) and refs:
            ref0 = refs[0]
            if isinstance(ref0, dict) and isinstance(ref0.get("number"), int):
                issue_num = ref0["number"]
        if issue_num is not None and _issue_has_needs_human(gh, target_repo, issue_num):
            continue
        return (pr_num, issue_num)
    return None


def _oldest_issue_number(issues: list[dict[str, Any]]) -> int | None:
    """Return the lowest valid issue ``number`` from ``issues``, or None.

    GitHub issue numbers increase monotonically with creation, so the
    lowest number is the oldest issue. The picker selects accepted /
    triaging issues oldest-first so a dependency-ordered seed set builds
    in the order it was authored -- e.g. ``ops.py`` (filed first, lowest
    number) is implemented and merged before the CLI/UI/identity seeds
    that import from it.

    Without this, ``gh issue list`` defaults to newest-first, so
    ``issues[0]`` is the most-recently-filed seed. Because ``implement``
    outranks ``triage`` in the picker, the newest seed would be built
    first; a consumer seed (e.g. the HI-5 identity test asserting
    ``cli.add is ops.add``) would then be implemented against a target
    where ``ops.py`` / ``cli.py`` do not yet exist, failing its gates and
    burning its fix-attempt budget into a needs-human escalation. Oldest-
    first makes a seeded dependency chain build cleanly and autonomously.
    """
    valid = [i.get("number") for i in issues if isinstance(i.get("number"), int)]
    return min(valid) if valid else None  # type: ignore[type-var]


def _needs_readiness_gate(state: State, issues: list[dict[str, Any]], num: int) -> bool:
    """True iff the accepted issue ``num`` should go through the readiness gate.

    Phase RG Step 3 idempotency: the gate re-runs only when the issue's CURRENT
    spec (title + body, hashed via the SAME
    :func:`void_furnace.readiness.gate.spec_hash` the gate uses) has no recorded
    ADMIT verdict. The gate records a TRACTABLE (admit) verdict while the issue
    stays ``factory:accepted``; it also records an escalate-bucket
    (INTRACTABLE / BLOCKED) verdict for forensics, but ONLY AFTER swapping the
    issue to needs-human (never while accepted). Discrimination is bucket-aware:

    - No verdict, or a verdict for a stale spec-hash (a re-edited spec) -> re-gate
      (return True).
    - A matching-spec-hash verdict in :data:`_ESCALATE_BUCKETS` -> re-gate
      (return True), NEVER short-circuit to implement. Under the normal invariant
      an escalated issue has left the accepted pool so this row is unobservable
      here; making the check bucket-aware is a defense-in-depth belt so that IF
      ``factory:accepted`` is ever re-added to a needs-human issue (an operator
      manually un-escalating without editing the spec, a future code path), the
      gate RE-RUNS and re-escalates rather than reading a reject row as an admit
      and dispatching the coder on gate-rejected work.
    - A matching-spec-hash TRACTABLE (admit) verdict -> the gate already admitted
      this exact spec, fall through to implement (return False).

    A best-effort ``get_readiness_verdict`` failure (missing table on a pre-RG3
    substrate state.db, etc.) surfaces as ``None`` and re-gates -- fail toward
    running the cheap deterministic gate rather than silently skipping it.
    """
    issue = next((i for i in issues if i.get("number") == num), None)
    if issue is None:  # pragma: no cover -- num came from issues
        return False
    digest = spec_hash(spec_text_from_issue(issue))
    verdict = state.get_readiness_verdict(num)
    if verdict is None:
        return True
    if verdict.get("spec_hash") != digest:
        return True
    # Matching spec-hash: only a TRACTABLE (admit) row short-circuits the gate.
    # An escalate-bucket row must re-gate so it can never re-admit the coder.
    return verdict.get("bucket") in _ESCALATE_BUCKETS


def _pick_next_action(
    gh: ModuleType, target_repo: str, state: State | None = None
) -> Action | None:
    """Priority: auto-merge > fix-pr > validate > readiness > implement > triage.

    auto-merge runs first so an approved+green PR finalizes before we
    spend cycles on lower-priority work; the cost is one extra `gh pr
    list` per tick, which is bounded.

    Bug #51: each pr-list branch filters out PRs whose linked issue
    carries ``factory:needs-human``. Without this, recovery-sweep-case-3/5/6
    escalations are silently overridden -- the picker keeps re-dispatching
    the PR even though the issue has been kicked to manual.

    Phase RG Step 3: the feasibility-reject intake gate sits BETWEEN validate
    and implement, behind the operator feature flag ``VF_READINESS_GATE``
    (default OFF -- the gate ships DARK). When the flag is OFF the readiness
    branch is skipped and an accepted issue goes straight to ``implement``, so
    the picker behavior is byte-identical to pre-RG3. When the flag is ON and
    ``state`` is provided (the production tick path), a ``factory:accepted``
    issue whose CURRENT spec-hash has no recorded readiness verdict returns a
    ``readiness`` action -- the gate judges it and escalates the infeasible
    buckets to needs-human before the coder ever runs. An issue with a verdict
    recorded for its current spec-hash (a TRACTABLE admit) falls through to
    ``implement``. When ``state`` is None (direct unit-test calls / callers
    that opt out) the gate is skipped and the accepted issue goes straight to
    ``implement`` -- the pre-RG3 behavior.
    """
    gh_json = getattr(gh, "_gh_json", None)

    # 1. auto-merge: PR labeled `factory:approved`
    try:
        if gh_json is None:
            out = []
        else:
            out = gh_json(
                [
                    "pr",
                    "list",
                    "--repo",
                    target_repo,
                    "--state",
                    "open",
                    "--label",
                    labels.APPROVED,
                    "--json",
                    "number,closingIssuesReferences,labels",
                ]
            )
    except Exception:  # noqa: BLE001
        out = []
    if isinstance(out, list) and out:
        pick = _first_eligible_pr(gh, target_repo, out)
        if pick is not None:
            pr_num, issue_num = pick
            return Action(kind="auto-merge", issue_number=issue_num, pr_number=pr_num)

    # 2. fix-pr: PR labeled `factory:needs-fix`
    try:
        if gh_json is None:
            out = []
        else:
            out = gh_json(
                [
                    "pr",
                    "list",
                    "--repo",
                    target_repo,
                    "--state",
                    "open",
                    "--label",
                    labels.NEEDS_FIX,
                    "--json",
                    "number,closingIssuesReferences,labels",
                ]
            )
    except Exception:  # noqa: BLE001
        out = []
    if isinstance(out, list) and out:
        pick = _first_eligible_pr(gh, target_repo, out)
        if pick is not None:
            pr_num, issue_num = pick
            return Action(kind="fix-pr", issue_number=issue_num, pr_number=pr_num)

    # 3. validate: PR labeled `factory:needs-review`
    try:
        if gh_json is None:
            out = []
        else:
            out = gh_json(
                [
                    "pr",
                    "list",
                    "--repo",
                    target_repo,
                    "--state",
                    "open",
                    "--label",
                    labels.NEEDS_REVIEW,
                    "--json",
                    "number,closingIssuesReferences,labels",
                ]
            )
    except Exception:  # noqa: BLE001
        out = []
    if isinstance(out, list) and out:
        pick = _first_eligible_pr(gh, target_repo, out)
        if pick is not None:
            pr_num, issue_num = pick
            return Action(kind="validate", issue_number=issue_num, pr_number=pr_num)

    # 4. readiness gate + implement: issue labeled `factory:accepted`
    # Oldest-first (lowest issue number) so dependency-ordered seeds build
    # in authored order -- see _oldest_issue_number.
    try:
        issues = gh.list_issues_by_label(target_repo, labels.ACCEPTED)
    except Exception:  # noqa: BLE001
        issues = []
    if issues:
        num = _oldest_issue_number(issues)
        if num is not None:
            # 4a. Readiness gate (Phase RG Step 3). Gated behind the operator
            # feature flag ``VF_READINESS_GATE`` (default OFF -- the gate ships
            # DARK). When the flag is OFF, this branch is skipped entirely and
            # the accepted issue goes straight to ``implement`` -- byte-identical
            # to the pre-RG3 behavior, so Steps 2-5 land INERT in production.
            # When ON and state is available, gate the oldest accepted issue: if
            # the gate has NOT judged its current spec-hash, dispatch the
            # deterministic readiness gate BEFORE the coder. A TRACTABLE verdict
            # recorded for the current spec-hash means the gate already admitted
            # this exact spec, so we fall through to implement. A re-edited spec
            # (verdict spec-hash != current) re-gates. state=None (unit tests /
            # opt-out) also skips the gate.
            if (
                state is not None
                and readiness_gate_enabled()
                and _needs_readiness_gate(state, issues, num)
            ):
                return Action(kind="readiness", issue_number=num, pr_number=None)
            return Action(kind="implement", issue_number=num, pr_number=None)

    # 5. triage: issue labeled `factory:triaging`
    try:
        issues = gh.list_issues_by_label(target_repo, labels.TRIAGING)
    except Exception:  # noqa: BLE001
        issues = []
    if issues:
        num = _oldest_issue_number(issues)
        if num is not None:
            return Action(kind="triage", issue_number=num, pr_number=None)

    return None


def _issue_label_names(issue: dict[str, Any]) -> set[str]:
    """Return the set of label names attached to ``issue``.

    ``gh issue view --json labels`` returns each label as either a dict
    (``{"name": "...", ...}``) or, on older / stub paths, a bare string.
    Both shapes flatten to a name string here.
    """
    out: set[str] = set()
    raw = issue.get("labels") or []
    if not isinstance(raw, list):
        return out
    for lbl in raw:
        if isinstance(lbl, dict):
            name = lbl.get("name")
            if isinstance(name, str):
                out.add(name)
        elif isinstance(lbl, str):
            out.add(lbl)
    return out


# Skip-reason literals returned by :func:`_pick_action_for_issue` and
# surfaced as the tick-row decision + as ``tick_for_issue``'s third
# return-tuple element. Used by harness compare to attribute pinned-tick
# no-ops to a specific cause instead of leaving the row's ``error``
# column blank.
PINNED_SKIP_CLOSED: Final[str] = "pinned-issue-closed"
PINNED_SKIP_ESCALATED: Final[str] = "pinned-issue-escalated"
PINNED_SKIP_NOT_RUNNABLE: Final[str] = "pinned-issue-not-runnable"
PINNED_SKIP_LOCKED: Final[str] = "orchestrator-locked"


def _pick_action_for_issue(
    gh: ModuleType,
    target_repo: str,
    issue_number: int,
) -> tuple[Action | None, str | None]:
    """Pick the next action for a SPECIFIC issue (M10 compare entry).

    Mirrors :func:`_pick_next_action` priority order (auto-merge >
    fix-pr > validate > implement > triage) but scoped to a single
    issue. Used by :func:`tick_for_issue` to bypass the label-scan
    picker so the harness A/B comparison can pin a tick to one seed.

    Returns ``(Action, None)`` when a workflow should dispatch.
    Returns ``(None, skip_reason)`` when the issue is not in a runnable
    state, where ``skip_reason`` is one of:

      - :data:`PINNED_SKIP_CLOSED` -- the issue is closed.
      - :data:`PINNED_SKIP_ESCALATED` -- the issue carries
        ``factory:needs-human``. Mirrors the bug-#51 escalation filter
        in :func:`_pick_next_action`: if the recovery sweep has kicked
        the issue to manual, a pinned tick MUST NOT override the
        decision by re-dispatching.
      - :data:`PINNED_SKIP_NOT_RUNNABLE` -- the issue is open, not
        escalated, but has no qualifying label (no PR, no
        ``factory:accepted`` / ``factory:triaging``).

    On any gh failure during the label scan we fall through to the
    no-action branch with :data:`PINNED_SKIP_NOT_RUNNABLE` so a
    transient outage does not silently disguise as a different cause.
    """
    try:
        issue = gh.get_issue(target_repo, issue_number)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "orchestrator.pin_get_issue_failed",
            extra={"issue_number": issue_number, "error": str(exc)},
        )
        return None, PINNED_SKIP_NOT_RUNNABLE

    state_field = issue.get("state")
    if isinstance(state_field, str) and state_field.upper() == "CLOSED":
        return None, PINNED_SKIP_CLOSED

    issue_labels = _issue_label_names(issue)
    # An escalated issue is operator-owned. The unpinned picker filters
    # via :func:`_first_eligible_pr`; the pinned picker enforces the
    # same invariant directly so a pinned tick can never re-dispatch on
    # a sweep-escalated seed.
    if labels.NEEDS_HUMAN in issue_labels:
        return None, PINNED_SKIP_ESCALATED

    # PR-bearing actions take precedence (auto-merge > fix-pr > validate)
    # so the pinned tick respects the same lifecycle as the unpinned
    # picker. We look up the PR linked to this issue once; the action
    # kind is then chosen by the PR's label.
    pr: dict[str, Any] | None = None
    try:
        pr = gh.get_pr_for_issue(target_repo, issue_number)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "orchestrator.pin_get_pr_failed",
            extra={"issue_number": issue_number, "error": str(exc)},
        )
        pr = None

    if isinstance(pr, dict):
        pr_num = pr.get("number")
        if isinstance(pr_num, int):
            pr_labels: set[str] = set()
            raw_pr_labels = pr.get("labels") or []
            if isinstance(raw_pr_labels, list):
                for lbl in raw_pr_labels:
                    if isinstance(lbl, dict):
                        name = lbl.get("name")
                        if isinstance(name, str):
                            pr_labels.add(name)
                    elif isinstance(lbl, str):
                        pr_labels.add(lbl)
            if labels.APPROVED in pr_labels:
                return (
                    Action(kind="auto-merge", issue_number=issue_number, pr_number=pr_num),
                    None,
                )
            if labels.NEEDS_FIX in pr_labels:
                return (
                    Action(kind="fix-pr", issue_number=issue_number, pr_number=pr_num),
                    None,
                )
            if labels.NEEDS_REVIEW in pr_labels:
                return (
                    Action(kind="validate", issue_number=issue_number, pr_number=pr_num),
                    None,
                )

    if labels.ACCEPTED in issue_labels:
        # Phase RG Step 3: the pinned picker does NOT run the readiness gate.
        # It is the M10 harness A/B-compare entry point, which pins a specific
        # issue to compare coder runs across model configs -- diverting a
        # pinned tick to a readiness action would defeat that. The pinned tick
        # still RESPECTS a readiness escalation (an issue the gate kicked to
        # needs-human is dropped above via PINNED_SKIP_ESCALATED); it just
        # doesn't itself gate. Only the production timer picker
        # (:func:`_pick_next_action`) runs the gate.
        return Action(kind="implement", issue_number=issue_number, pr_number=None), None
    if labels.TRIAGING in issue_labels:
        return Action(kind="triage", issue_number=issue_number, pr_number=None), None

    return None, PINNED_SKIP_NOT_RUNNABLE


# ----------------------------------------------------------------------
# R4 -- Per-issue escalation ceilings (fix-pr gate)
#
# Three independent gates that run BEFORE dispatching the coder on a
# fix-pr action. Any trip escalates the issue to factory:needs-human +
# records the gate kind in escalation_reasons so retros can attribute.
#
# Cheapest-first ordering (one jsonl sweep / one SQLite SELECT / two git
# subprocesses + a local run-dir walk) so a cost trip short-circuits the
# more expensive convergence probe.
# ----------------------------------------------------------------------


def _build_run_to_issue_map(runs_dir: Path) -> dict[str, int]:
    """Scan ``runs/<id>/meta.json`` and return ``{run_id: issue_number}``.

    Mirrors ``forensics._build_run_to_issue_map``. Cheap at the
    ~10s-of-runs-per-iteration scale we operate at. Silently tolerates
    missing / partial / malformed meta.json files. Returns empty dict
    when ``runs_dir`` is missing.

    Kept local rather than imported from ``forensics`` because the
    forensics module pulls in argparse + difflib at import time and the
    orchestrator is the hot path. R4 documents that a future refactor
    can DRY these into a shared module.
    """
    out: dict[str, int] = {}
    if not runs_dir.exists():
        return out
    for child in runs_dir.iterdir():
        if not child.is_dir():
            continue
        meta = child / "meta.json"
        if not meta.exists():
            continue
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        issue_number = data.get("issue_number")
        if isinstance(issue_number, int) and not isinstance(issue_number, bool):
            out[child.name] = issue_number
    return out


def _cost_for_issue(
    ledger_path: Path,
    runs_dir: Path,
    issue_number: int,
) -> float:
    """Sum ``usd_signal`` from cost-ledger rows for ``issue_number``.

    Mirrors ``forensics._cost_for_issue`` minus the per-iteration
    filter (R4 ceilings are not iteration-scoped -- a stuck issue is
    stuck regardless of which iteration the operator runs it under).
    Returns 0.0 when the ledger file is missing.
    """
    if not ledger_path.exists():
        return 0.0
    run_to_issue = _build_run_to_issue_map(runs_dir)
    total = 0.0
    try:
        with ledger_path.open("r", encoding="utf-8") as f:
            for line in f:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    row = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict):
                    continue
                run_id = row.get("run_id")
                if not isinstance(run_id, str):
                    continue
                if run_to_issue.get(run_id) != issue_number:
                    continue
                signal = row.get("usd_signal")
                if isinstance(signal, int | float) and not isinstance(signal, bool):
                    total += float(signal)
    except OSError:
        return 0.0
    return total


def _in_progress_age_seconds(state: State, issue_number: int, now: datetime) -> float | None:
    """Return seconds since the most-recent ``add factory:in-progress``
    transition for ``issue_number``, or ``None`` if no such row exists.

    R4 time gate: when the issue has been in-progress longer than
    ``PER_ISSUE_TIME_CEILING_S`` we escalate. Unlike forensics's
    ``_in_flight_seconds`` (which looks at the latest transition of any
    kind), this scans for the LATEST add of the specific
    ``factory:in-progress`` label -- a subsequent remove (e.g. a
    needs-fix transition that didn't actually finish the issue) does NOT
    reset the in-progress clock.
    """
    rows = state.list_label_transitions(issue_number)
    if not rows:
        return None
    # Newest first per state.list_label_transitions docstring.
    for row in rows:
        if row.get("op") != "add":
            continue
        if row.get("label") != labels.IN_PROGRESS:
            continue
        iso = row.get("transitioned_at")
        if not isinstance(iso, str):
            continue
        try:
            ts = datetime.fromisoformat(iso)
        except ValueError:
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        delta = (now - ts).total_seconds()
        return max(delta, 0.0)
    return None


def _git_diff_against_master(clone: Path, *, timeout_s: int = 30) -> str | None:
    """Return the unified diff of ``clone``'s HEAD vs ``master``, or ``None``.

    Used by the convergence gate to extract a prior coder run's
    produced diff from the saved clone directory under
    ``runs/<run_id>/clone/``. Returns ``None`` on any failure
    (clone gone, not a git repo, master ref missing, subprocess
    timeout) -- the convergence gate is best-effort by contract.
    """
    if not clone.is_dir() or not (clone / ".git").exists():
        return None
    import subprocess

    try:
        result = subprocess.run(  # noqa: PLW1510 -- explicit rc check
            ["git", "-C", str(clone), "diff", "master", "HEAD"],
            capture_output=True,
            text=True,
            shell=False,
            timeout=timeout_s,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def _git_head_sha(clone: Path, *, timeout_s: int = 30) -> str | None:
    """Return the full HEAD commit SHA of ``clone``, or ``None``.

    Used by the convergence gate to dedupe candidate coder runs by the
    WORK they produced: a run that checked out the PR branch and
    committed nothing (a ``no_diff`` fix run) has the same HEAD SHA as
    the run before it, so it is not a distinct attempt. Same
    best-effort subprocess pattern as ``_git_diff_against_master``:
    returns ``None`` on any failure (clone gone, not a git repo,
    subprocess timeout, non-zero return).
    """
    if not clone.is_dir() or not (clone / ".git").exists():
        return None
    import subprocess

    try:
        result = subprocess.run(  # noqa: PLW1510 -- explicit rc check
            ["git", "-C", str(clone), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            shell=False,
            timeout=timeout_s,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _recent_coder_run_diffs(
    runs_dir: Path,
    issue_number: int,
    *,
    limit: int = 2,
) -> list[str]:
    """Return up to ``limit`` non-empty diffs of the most-recent coder
    runs for ``issue_number``, most-recent first.

    Walks every ``runs/<id>/meta.json``, keeps rows whose ``role`` is
    ``"coder"`` and ``issue_number`` matches. Sorts by ``started_at``
    descending. For each candidate (newest first), recomputes the diff
    via ``git diff master HEAD`` against the saved clone, skipping runs
    whose clone is gone or yields an empty diff, until ``limit`` diffs
    are collected.

    Used by the convergence gate, which needs >= 2 DISTINCT coder runs
    to mean anything -- it compares the two most-recent runs' diffs.
    "Distinct" means distinct WORK, keyed on the clone HEAD SHA:

    - A candidate whose clone HEAD SHA was already seen (newest first)
      did no new work and is skipped. This is the normal path and
      correctly KEEPS two REAL attempts whose trees happen to be
      identical -- they have distinct HEAD SHAs, so both are collected
      and the gate still fires (identical trees from two genuine
      attempts are the strongest true-convergence signal).
    - A candidate whose HEAD cannot be resolved (``_git_head_sha``
      returns ``None`` -- rev-parse missing/timeout/error) is FAIL-CLOSED
      skipped. ``_git_head_sha`` (``git rev-parse HEAD``) and
      ``_git_diff_against_master`` (``git diff master HEAD``) are two
      independent subprocess calls with separate timeouts, so a run's
      HEAD can be unknown while its diff resolves. A run we cannot
      identify must not be allowed to false-count as a distinct attempt,
      so it is dropped. This biases toward NOT firing the gate -- the
      safe direction: a missed escalation merely grants one more coder
      attempt (backstopped by the fix-attempt cap + the time/cost
      ceilings), whereas a false escalation terminally kills the issue.

    On the FIRST fix-pr there is only the implement run, so the gate
    gets a single-element list and skips.

    Two live bugs this guards against, both false-escalating
    convergence_1.00 before the coder got a budgeted second attempt:

    - 2026-06-01 (#65/#66): the prior implementation compared the PR
      diff against the most-recent run -- but on the first fix-pr that
      run IS the one that opened the PR, so it self-compared to ratio
      1.0. Fixed by requiring >= 2 runs on disk.
    - 2026-07-04 (void_furnace_calc#191): a ``no_diff`` fix run checked
      out the PR branch and committed nothing, so its clone HEAD equaled
      the implement run's HEAD and its ``git diff master HEAD`` was
      byte-identical. Counting it as a second run tripped the gate at
      ratio 1.0. Fixed by the HEAD-SHA dedupe below -- dedupe on
      distinct HEAD (distinct work), NOT on diff-content equality: two
      REAL attempts producing identical trees have distinct HEAD SHAs
      and must still fire the gate. The fail-closed head-None skip closes
      the transient rev-parse-fails-but-diff-succeeds gap that would
      otherwise reopen this bug: the no_diff run is the NEWEST candidate,
      so a content-only fallback that deduped solely against
      already-collected diffs would process it FIRST (nothing to match)
      and still collect the implement run's identical diff -- exactly the
      ordering that occurs in production.
    """
    if not runs_dir.exists():
        return []
    candidates: list[tuple[str, str]] = []  # (started_at, run_id)
    for child in runs_dir.iterdir():
        if not child.is_dir():
            continue
        meta_path = child / "meta.json"
        if not meta_path.exists():
            continue
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        if data.get("role") != "coder":
            continue
        run_issue = data.get("issue_number")
        if not isinstance(run_issue, int) or run_issue != issue_number:
            continue
        started_at = data.get("started_at")
        if not isinstance(started_at, str):
            continue
        candidates.append((started_at, child.name))
    candidates.sort(reverse=True)
    diffs: list[str] = []
    seen_heads: set[str] = set()
    for _started, run_id in candidates:
        clone = runs_dir / run_id / "clone"
        # Establish the run's WORK identity by its clone HEAD SHA. A run whose
        # HEAD cannot be resolved (rev-parse missing/timeout/error) is
        # FAIL-CLOSED skipped: we cannot prove it is a distinct attempt, so it
        # must not be allowed to false-count as a second run and trip the
        # convergence gate. rev-parse and `diff master HEAD` are independent
        # subprocess calls, so a run's HEAD can be unknown while its diff
        # resolves -- dropping the run biases toward NOT firing the gate (the
        # safe direction; a missed escalation just grants one more attempt).
        head = _git_head_sha(clone)
        if head is None:
            continue
        # Dedupe by clone HEAD SHA: a run whose HEAD was already seen (newer)
        # did no new work -- e.g. a no_diff fix run that checked out the PR
        # branch and committed nothing. Skip it so it does not false-count as
        # a second distinct attempt (2026-07-04 incident). Two REAL
        # distinct-HEAD attempts with identical trees are correctly KEPT here
        # -- distinct HEADs, so both are collected and the gate still fires.
        if head in seen_heads:
            continue
        seen_heads.add(head)
        diff = _git_diff_against_master(clone)
        if diff is not None and diff.strip():
            diffs.append(diff)
            if len(diffs) >= limit:
                break
    return diffs


def _changed_content_lines(diff_text: str) -> Counter[str]:
    """Return a multiset of the CHANGED-content lines in a unified diff.

    Keeps only the ``+``/``-`` body lines, dropping the ``+++``/``---``
    file headers, the ``@@`` hunk headers, ``diff --git`` lines, and the
    unchanged context lines. Mirrors ``forensics._count_diff_lines``'s
    inclusion rules so the two agree on what counts as a "changed line".
    A ``Counter`` (multiset, not a set) so two identical changed lines in
    one diff are not collapsed -- the delta below must see the true count.
    """
    counts: Counter[str] = Counter()
    for line in diff_text.splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+") or line.startswith("-"):
            counts[line] += 1
    return counts


def _round_delta_line_count(older_diff: str, newer_diff: str) -> int:
    """Return the PER-ROUND DELTA size between two cumulative coder diffs.

    ``older_diff`` and ``newer_diff`` are each a ``git diff master HEAD``
    of a consecutive coder run's clone (the whole PR, not just that
    round's incremental change). The two clones are SEPARATE checkouts, so
    we cannot ``git diff H_old H_new`` across them; instead we derive the
    delta from the two cumulative diffs directly: the size of the
    symmetric difference of their changed-content-line multisets -- i.e.
    how many ``+``/``-`` lines the newer round introduced OR dropped
    relative to the older round.

    Why this and NOT ``SequenceMatcher(...).ratio()`` on the cumulative
    diffs (the pre-CV gate): on a large PR the two consecutive diffs share
    the whole unchanged PR body, so their similarity ratio is ~0.99 for
    ANY small responsive fix -- the ratio is dominated by shared lines and
    escalates by construction (the #199 false-escalation). The delta SIZE
    is immune to that: shared lines cancel in the symmetric difference, so
    a genuine fix yields a substantive count while a re-emitted / near-noop
    change yields ~0. An absolute count, not a ratio -- any normalization
    would re-introduce the shared-body domination.
    """
    older = _changed_content_lines(older_diff)
    newer = _changed_content_lines(newer_diff)
    # Multiset symmetric difference: lines only-in-older plus only-in-newer.
    symmetric_diff = (older - newer) + (newer - older)
    return sum(symmetric_diff.values())


@dataclass(frozen=True)
class _ValidatorEvidence:
    """Deterministic gate evidence read from ONE validator run's run-dir.

    Both fields come from CRITIC-side artifacts the validator persists
    (``exit_codes.json`` + ``validator_gates.txt``), never from a
    coder-authored artifact -- reading them here is holdout-safe.
    """

    red_gate_count: int
    # None when the pytest gate output could not be located/parsed for
    # this run (early-return run, missing artifact, non-standard summary).
    pytest_fail_count: int | None


def _read_validator_exit_codes(run_dir: Path) -> dict[str, int] | None:
    """Read ``runs/<id>/exit_codes.json`` as a ``{key: exit_code}`` map.

    The validator writes one entry per quality-gate command string (plus
    the role subprocess's own exit code) via
    ``RunDir.update_exit_codes``. Returns ``None`` when the file is
    absent (an early-return validator run that never ran gates) or
    unreadable/malformed -- callers treat that as "no deterministic
    evidence for this run".
    """
    path = run_dir / "exit_codes.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    out: dict[str, int] = {}
    for key, value in data.items():
        if isinstance(key, str) and isinstance(value, int):
            out[key] = value
    return out


def _pytest_fail_count(run_dir: Path) -> int | None:
    """Best-effort pytest fail count from ``runs/<id>/validator_gates.txt``.

    ``_persist_run_artifacts`` writes each gate as a ``$ <command>`` /
    ``[exit_code=..]`` / ``--- stdout ---`` block; the pytest gate's
    stdout carries pytest's summary line (``N failed, M passed in ...``).
    We scope the search to the pytest gate's block (delimited by the next
    ``$ `` command line) so a stray "failed" in another gate can't leak
    in, then read the ``N failed`` count (``0`` when the summary shows
    only ``passed``). Returns ``None`` when the artifact is absent, has no
    pytest gate, or the summary can't be parsed -- red-gate count alone
    then carries the signal (an acceptable v1 fallback).
    """
    path = run_dir / "validator_gates.txt"
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    # Split into per-gate blocks on the ``$ <command>`` boundary lines.
    pytest_body: list[str] | None = None
    body: list[str] = []
    capturing = False
    for line in text.splitlines():
        if line.startswith("$ "):
            if capturing:
                pytest_body = body
                break
            capturing = "pytest" in line
            body = []
            continue
        if capturing:
            body.append(line)
    if pytest_body is None and capturing:
        pytest_body = body
    if pytest_body is None:
        return None
    block = "\n".join(pytest_body)
    failed = re.search(r"(\d+) failed", block)
    if failed is not None:
        return int(failed.group(1))
    if re.search(r"\d+ passed", block):
        return 0
    return None


def _recent_validator_run_evidence(
    runs_dir: Path,
    pr_number: int,
    *,
    limit: int = 2,
) -> list[_ValidatorEvidence]:
    """Return deterministic evidence for the most-recent validator runs.

    MIRRORS ``_recent_coder_run_diffs``' meta.json walk, but keeps
    ``role == "validator"`` rows and matches on ``pr_number``: the
    validator records ``issue_number == pr_number`` in its meta.json
    (``workflows/validator.py`` inits the run-dir with the PR number),
    whereas the coder records the real issue number. Sorts by
    ``started_at`` descending and reads each run's ``exit_codes.json`` +
    ``validator_gates.txt``, skipping runs with no readable deterministic
    artifact, until ``limit`` evidence rows are collected (newest first).
    """
    if not runs_dir.exists():
        return []
    candidates: list[tuple[str, str]] = []  # (started_at, run_id)
    for child in runs_dir.iterdir():
        if not child.is_dir():
            continue
        meta_path = child / "meta.json"
        if not meta_path.exists():
            continue
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        if data.get("role") != "validator":
            continue
        run_issue = data.get("issue_number")
        if not isinstance(run_issue, int) or run_issue != pr_number:
            continue
        started_at = data.get("started_at")
        if not isinstance(started_at, str):
            continue
        candidates.append((started_at, child.name))
    candidates.sort(reverse=True)
    evidence: list[_ValidatorEvidence] = []
    for _started, run_id in candidates:
        run_dir = runs_dir / run_id
        exit_codes = _read_validator_exit_codes(run_dir)
        if exit_codes is None:
            continue
        red_gate_count = sum(1 for code in exit_codes.values() if code != 0)
        evidence.append(
            _ValidatorEvidence(
                red_gate_count=red_gate_count,
                pytest_fail_count=_pytest_fail_count(run_dir),
            )
        )
        if len(evidence) >= limit:
            break
    return evidence


def _validator_evidence_improved(runs_dir: Path, pr_number: int) -> bool:
    """Return ``True`` when the two most-recent validator runs show the
    deterministic gates getting GREENER for this PR.

    "Improved" = the newer run's red-gate count strictly decreased, OR
    (when both runs have a parsed pytest fail count) the newer run's
    pytest fail count strictly decreased. This is the AUTHORITATIVE
    convergence-reset signal: if the coder is making the objective gates
    greener it is converging on success, not stalling, so the convergence
    gate must NOT escalate regardless of diff similarity.

    Fail-safe: needs two validator runs each carrying readable
    deterministic evidence; anything less returns ``False`` (no positive
    proof of progress -> do not suppress the gate). Holdout-safe: reads
    only validator-authored gate artifacts.
    """
    recent = _recent_validator_run_evidence(runs_dir, pr_number, limit=2)
    if len(recent) < 2:
        return False
    newer, older = recent[0], recent[1]
    if newer.red_gate_count < older.red_gate_count:
        return True
    if (
        newer.pytest_fail_count is not None
        and older.pytest_fail_count is not None
        and newer.pytest_fail_count < older.pytest_fail_count
    ):
        return True
    return False


def _check_escalation_ceilings(
    state: State,
    config: Config,
    gh: ModuleType,
    issue_number: int,
    pr_number: int | None,
) -> tuple[str, str] | None:
    """Three-gate early-escalation check.

    Returns ``None`` to proceed with coder dispatch, or
    ``(reason, gate)`` to escalate. ``reason`` is the
    ``<gate>_<value>`` string written to ``escalation_reasons``;
    ``gate`` is the short tag ("cost" / "time" / "convergence") used
    for the structured log + telemetry.

    Gates run cheapest-first so a cost trip short-circuits the more
    expensive convergence probe:
      1. cost  -- single jsonl sweep + dict lookup
      2. time  -- single SQLite SELECT
      3. convergence -- two local git subprocesses (the recent coder-run
                        diffs) + a local run-dir filesystem walk for the
                        deterministic-progress override
    """
    # Gate 1: cost ceiling.
    cost_usd = _cost_for_issue(config.cost_ledger_path, config.runs_dir, issue_number)
    if cost_usd >= PER_ISSUE_COST_CEILING_USD:
        reason = f"cost_ceiling_{PER_ISSUE_COST_CEILING_USD:.2f}usd"
        return (reason, "cost")

    # Gate 2: time-in-state ceiling.
    age_s = _in_progress_age_seconds(state, issue_number, datetime.now(UTC))
    if age_s is not None and age_s >= PER_ISSUE_TIME_CEILING_S:
        reason = f"time_ceiling_{int(PER_ISSUE_TIME_CEILING_S)}s"
        return (reason, "time")

    # Gate 3: convergence detector. Compares the two most-recent DISTINCT
    # coder runs for the issue. Requires >= 2 runs on disk: on the first
    # fix-pr there is only the implement run, so we skip cleanly (a lone
    # run cannot be compared against itself without false-escalating at
    # ratio 1.0 -- the live 2026-06-01 bug). Best-effort: also skips when
    # clones were cleaned up or diffs are empty.
    if pr_number is None:
        return None
    recent_diffs = _recent_coder_run_diffs(config.runs_dir, issue_number, limit=2)
    if len(recent_diffs) < 2:
        return None

    # Phase CV Step 1 -- deterministic-progress override (AUTHORITATIVE).
    # NEVER escalate on convergence when the last two validator runs' gate
    # evidence IMPROVED (red-gate count and/or pytest fail count decreased):
    # the coder is making the objective gates greener, so it is converging
    # ON SUCCESS, not stalling. This is a cheap local run-dir walk and reads
    # only critic-side gate artifacts (holdout-safe). It runs BEFORE the
    # diff comparison so a genuine responsive fix (e.g. the green, mergeable
    # PR #199) is never killed by any residual diff similarity.
    if _validator_evidence_improved(config.runs_dir, pr_number):
        return None

    # Phase CV Step 1 -- delta-based stall detector. The pre-CV gate scored
    # SequenceMatcher(...).ratio() on the two CUMULATIVE `git diff master
    # HEAD` diffs, which is ~0.99 for a small responsive fix on a large PR
    # by construction (shared PR body dominates) -- it false-escalated the
    # green PR #199 as convergence_0.99. Score the per-round DELTA instead:
    # a re-emitted / near-noop change moves ~0 changed lines (a true stall),
    # while a genuine fix moves a substantive count. The cumulative ratio is
    # kept only as a forensic breadcrumb in the reason string.
    delta = _round_delta_line_count(recent_diffs[1], recent_diffs[0])
    if delta <= CONVERGENCE_MIN_DELTA_LINES:
        ratio = difflib.SequenceMatcher(None, recent_diffs[1], recent_diffs[0]).ratio()
        reason = f"convergence_delta{delta}_sim{ratio:.2f}"
        return (reason, "convergence")
    return None


def _apply_ceiling_escalation(
    state: State,
    config: Config,
    gh: ModuleType,
    issue_number: int,
    pr_number: int | None,
    run_id: str,
    reason: str,
    gate: str,
) -> None:
    """Record + label-flip an escalation triggered by an R4 ceiling trip.

    Mirrors the label-pair pattern from ``coder._on_failure`` for the
    ``fix_attempts >= MAX_FIX_ATTEMPTS`` branch:
      - record_escalation_reason (R4-specific)
      - gh.add_label(factory:needs-human) + record_label_transition
      - gh.remove_label(factory:in-progress) + record_label_transition

    All gh ops are best-effort; failures log but never raise. The
    escalation_reason row is the durable record that the gate fired,
    regardless of whether the label flip eventually succeeds.
    """
    try:
        state.record_escalation_reason(issue_number, reason)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "orchestrator.r4_record_reason_failed",
            extra={"issue_number": issue_number, "reason": reason, "error": str(exc)},
        )
    _emit_event(
        "orchestrator.escalation",
        issue_number=issue_number,
        pr_number=pr_number,
        reason=reason,
        gate=gate,
        run_id=run_id,
    )
    logger.warning(
        "orchestrator.escalation",
        extra={
            "issue_number": issue_number,
            "pr_number": pr_number,
            "reason": reason,
            "gate": gate,
            "run_id": run_id,
        },
    )
    try:
        gh.add_label(config.target_repo, issue_number, labels.NEEDS_HUMAN)
        state.record_label_transition(
            issue_number,
            op="add",
            label=labels.NEEDS_HUMAN,
            role="orchestrator",
            run_id=run_id,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "orchestrator.r4_needs_human_add_failed",
            extra={"issue_number": issue_number, "error": str(exc)},
        )
    try:
        gh.remove_label(config.target_repo, issue_number, labels.IN_PROGRESS)
        state.record_label_transition(
            issue_number,
            op="remove",
            label=labels.IN_PROGRESS,
            role="orchestrator",
            run_id=run_id,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "orchestrator.r4_in_progress_remove_failed",
            extra={"issue_number": issue_number, "error": str(exc)},
        )


# ----------------------------------------------------------------------
# Workflow dispatch (Step 1.1: stubs; Steps 1.2-1.6 land real impls)
# ----------------------------------------------------------------------


def _dispatch_workflow(
    action: Action,
    config: Config,
    state: State,
    gh: ModuleType,
    cost_ledger: CostLedger,
    run_id: str,
    iteration_id: int | None = None,
) -> str | None:
    """Call the right workflow for `action`.

    Workflow modules import lazily so a missing module (e.g. coder/validator
    until their step lands) doesn't import-error a tick that picks a
    different action. Tests typically monkeypatch this whole function.

    ``iteration_id`` (V2 Phase A) is the open-iteration id read once at
    tick start; ``None`` means no iteration is open. Forwarded to every
    workflow that writes telemetry (cost_ledger + run_dir) so the field
    propagates without each workflow re-querying state.

    Returns the auto-merge outcome literal (``"MERGED"`` |
    ``"ALREADY_MERGED_NOOP"`` | ``"CI_PENDING_NOOP"`` |
    ``"REVERTED_TO_NEEDS_FIX"`` | ``"MERGE_FAIL"``) when ``action.kind ==
    "auto-merge"``; ``None`` for every other action kind. Caller stamps
    the literal on the dispatched tick row so downstream consumers can
    distinguish a genuine merge from a no-op or reverted attempt.
    """
    _emit_event(
        "orchestrator.dispatch",
        action=action.kind,
        issue=action.issue_number,
        pr=action.pr_number,
        run_id=run_id,
        iteration_id=iteration_id,
    )
    if action.kind == "triage":
        if action.issue_number is None:
            logger.warning("orchestrator.triage.no_issue_number")
            return None
        from void_furnace.workflows import triage as triage_workflow

        triage_workflow.run(
            config,
            action.issue_number,
            run_id,
            gh=gh,
            cost_ledger=cost_ledger,
            state=state,
            iteration_id=iteration_id,
        )
        return None
    if action.kind == "readiness":
        # Phase RG Step 3: feasibility-reject intake gate. Runs the zero-model
        # deterministic readiness judge over the issue spec and escalates the
        # infeasible buckets to needs-human. Dispatches NO coder + makes NO
        # model call -- it is a pure label + DB + comment transition, so it is
        # NOT wrapped like the coder/validator workflows (no cost_ledger, no
        # SubprocessUnkillable surface).
        if action.issue_number is None:
            logger.warning("orchestrator.readiness.no_issue_number")
            return None
        from void_furnace.readiness.gate import run_readiness_gate

        run_readiness_gate(gh, state, config.target_repo, action.issue_number)
        return None
    if action.kind == "implement":
        if action.issue_number is None:
            logger.warning("orchestrator.implement.no_issue_number")
            return None
        from void_furnace.workflows import coder as coder_workflow

        coder_workflow.run(
            config,
            action.issue_number,
            run_id,
            gh=gh,
            state=state,
            cost_ledger=cost_ledger,
            iteration_id=iteration_id,
        )
        return None
    if action.kind == "validate":
        if action.pr_number is None:
            logger.warning("orchestrator.validate.no_pr_number")
            return None
        from void_furnace.workflows import validator as validator_workflow

        validator_workflow.run(
            config,
            action.pr_number,
            run_id,
            gh=gh,
            cost_ledger=cost_ledger,
            state=state,
            iteration_id=iteration_id,
        )
        return None
    if action.kind == "auto-merge":
        if action.pr_number is None:
            logger.warning("orchestrator.auto_merge.no_pr_number")
            return None
        from void_furnace.workflows import auto_merge as auto_merge_workflow

        result = auto_merge_workflow.run(config, action.pr_number, gh=gh, state=state)
        return str(result.outcome)
    if action.kind == "fix-pr":
        # `factory:needs-fix` PR: re-invoke the coder on the original
        # issue. The coder workflow detects the existing PR via
        # ``gh.get_pr_for_issue`` and reuses its branch
        # (push --force-with-lease + relabel needs-fix -> needs-review)
        # rather than opening a new PR (bug #50). On failure
        # ``fix_attempts`` is bumped via state; the recovery sweep
        # escalates to ``factory:needs-human`` once
        # ``fix_attempts >= FIX_BUDGET``.
        if action.issue_number is None:
            logger.warning("orchestrator.fix_pr.no_issue_number")
            return None
        from void_furnace.workflows import coder as coder_workflow

        coder_workflow.run(
            config,
            action.issue_number,
            run_id,
            gh=gh,
            state=state,
            cost_ledger=cost_ledger,
            iteration_id=iteration_id,
        )
        return None
    return None


# ----------------------------------------------------------------------
# SubprocessUnkillable handler
# ----------------------------------------------------------------------


def _handle_subprocess_unkillable(
    exc: SubprocessUnkillable,
    action: Action,
    config: Config,
    gh: ModuleType,
    state: State,
    run_id: str,
) -> None:
    _emit_event(
        "subprocess_unkillable",
        run_id=run_id,
        issue=action.issue_number,
        pr=action.pr_number,
        action=action.kind,
        error=str(exc),
    )
    if action.issue_number is not None:
        body = f"subprocess unkillable, manual cleanup required\n\nLink: runs/{run_id}/"
        try:
            gh.comment(config.target_repo, action.issue_number, body)
        except Exception:  # noqa: BLE001
            logger.warning("orchestrator.unkillable.comment_failed")
        try:
            gh.add_label(config.target_repo, action.issue_number, labels.NEEDS_HUMAN)
            state.record_label_transition(
                action.issue_number,
                op="add",
                label=labels.NEEDS_HUMAN,
                role="orchestrator",
                run_id=run_id,
            )
        except Exception:  # noqa: BLE001
            logger.warning("orchestrator.unkillable.add_label_failed")
        try:
            gh.remove_label(config.target_repo, action.issue_number, labels.IN_PROGRESS)
            state.record_label_transition(
                action.issue_number,
                op="remove",
                label=labels.IN_PROGRESS,
                role="orchestrator",
                run_id=run_id,
            )
        except Exception:  # noqa: BLE001
            pass
        try:
            state.release_target_lock(action.issue_number, run_id)
        except Exception:  # noqa: BLE001
            pass


# ----------------------------------------------------------------------
# Tick entry point
# ----------------------------------------------------------------------


def tick(
    config: Config,
    *,
    gh: ModuleType | None = None,
    today_utc: date | None = None,
) -> int:
    """Run a single orchestrator tick. Returns the process exit code."""
    config.ensure_dirs()
    gh = gh or github_module
    today_utc = today_utc or datetime.now(UTC).date()
    started = time.monotonic()
    run_id = str(ULID())

    # Phase M-late ML1 (#124): resolve the active harness version once
    # per tick entry and pass it through to every ``_emit_tick_row``
    # call (including the already-running noop path below). Per D2,
    # stamping is unconditional -- including noops -- so soak forensics
    # can attribute any tick to a concrete snapshot. ``current()`` is
    # a small disk read; doing it before the lockfile attempt is cheap
    # and means the already-running fallback row also carries the
    # field.
    harness_version_id = _resolve_harness_version_id()

    try:
        with _tick_lockfile(config.lockfile_path):
            return _tick_inner(
                config, gh, today_utc, started, run_id, harness_version_id=harness_version_id
            )
    except AlreadyRunning:
        _emit_event("orchestrator.already_running", lockfile=str(config.lockfile_path))
        # Best-effort tick row. Lockfile dir may not yet exist for telemetry,
        # but config.ensure_dirs above made it.
        _emit_tick_row(
            config,
            action="noop",
            decision="already-running",
            issue_number=None,
            run_id=None,
            duration_ms=int((time.monotonic() - started) * 1000),
            harness_version_id=harness_version_id,
        )
        return 0


def tick_for_issue(
    config: Config,
    issue_number: int,
    *,
    gh: ModuleType | None = None,
    today_utc: date | None = None,
) -> tuple[int, str, str | None]:
    """Run one tick PINNED to a specific issue.

    Returns ``(rc, run_id, skip_reason)`` where ``skip_reason`` is one
    of :data:`PINNED_SKIP_CLOSED`, :data:`PINNED_SKIP_ESCALATED`,
    :data:`PINNED_SKIP_NOT_RUNNABLE`, :data:`PINNED_SKIP_LOCKED`, or
    ``None`` when a workflow actually dispatched.

    Phase M Step M10 entry point for the harness A/B comparison: the
    pinned tick bypasses the global label-scan picker
    (:func:`_pick_next_action`) and instead resolves the action from
    the named issue's own current state via
    :func:`_pick_action_for_issue`. Pinned ticks respect
    ``factory:needs-human`` escalation -- if the recovery sweep has
    kicked the issue to manual, the tick is a no-op with
    :data:`PINNED_SKIP_ESCALATED`.

    The PRODUCTION timer path (``cmd_tick`` -> :func:`tick`) is
    unchanged; this is an opt-in alternative entry point. All other
    tick mechanics -- lockfile, recovery sweep, paused/budget checks,
    R4 ceilings, dispatch, telemetry, ticks.jsonl row -- work
    identically.

    The ``run_id`` return value is the ULID the tick used for its
    ``runs/<id>/`` directory + cost-ledger rows. Compare reads back
    telemetry from that path so it can extract ``pr_merged`` /
    ``cost_usd`` after the tick completes.
    """
    config.ensure_dirs()
    gh = gh or github_module
    today_utc = today_utc or datetime.now(UTC).date()
    started = time.monotonic()
    run_id = str(ULID())
    skip_reason_out: dict[str, str | None] = {"reason": None}

    # Phase M-late ML1 (#124): same one-call-per-tick pattern as
    # ``tick`` -- stamp every ``_emit_tick_row`` (including the
    # already-running noop) with the harness version.
    harness_version_id = _resolve_harness_version_id()

    try:
        with _tick_lockfile(config.lockfile_path):
            rc = _tick_inner(
                config,
                gh,
                today_utc,
                started,
                run_id,
                pin_issue_number=issue_number,
                skip_reason_out=skip_reason_out,
                harness_version_id=harness_version_id,
            )
    except AlreadyRunning:
        _emit_event("orchestrator.already_running", lockfile=str(config.lockfile_path))
        _emit_tick_row(
            config,
            action="noop",
            decision="already-running",
            issue_number=issue_number,
            run_id=None,
            duration_ms=int((time.monotonic() - started) * 1000),
            harness_version_id=harness_version_id,
        )
        return 0, run_id, PINNED_SKIP_LOCKED
    return rc, run_id, skip_reason_out["reason"]


def _tick_inner(
    config: Config,
    gh: ModuleType,
    today_utc: date,
    started_monotonic: float,
    run_id: str,
    *,
    pin_issue_number: int | None = None,
    skip_reason_out: dict[str, str | None] | None = None,
    harness_version_id: str | None = None,
) -> int:
    state = State(config.db_path)
    cost_ledger = CostLedger(config.cost_ledger_path, config.runs_dir, config.daily_budget_usd)
    try:
        # V2 Phase A: read the current open iteration ONCE at tick
        # start; cache the id in a local var and thread through every
        # downstream writer. A query failure (sqlite corruption mid-tick
        # would be exotic) is best-effort — we log and fall back to
        # None so the tick still completes and emits its telemetry.
        try:
            current_iteration = state.iteration_current()
        except Exception as exc:  # noqa: BLE001 -- best-effort observability
            logger.warning("orchestrator.iteration_current_failed", extra={"error": str(exc)})
            current_iteration = None
        iteration_id: int | None = (
            int(current_iteration["iteration_id"]) if current_iteration is not None else None
        )

        # Phase N Step N2: autoresearch lock guard. When the operator's
        # autoresearch CLI subprocess holds the lock, the factory tick
        # skips cleanly -- no recovery sweep, no label scans, no
        # dispatch. Cheap SELECT before any other tick work. SEPARATE
        # from the per-tick lockfile (KDD-9) above; the two locks guard
        # different shared resources (plan §6.2).
        try:
            autoresearch_holder = autoresearch_lock.is_held(state)
        except Exception as exc:  # noqa: BLE001 -- guard must never crash the tick
            logger.warning("orchestrator.autoresearch_lock_check_failed", extra={"error": str(exc)})
            autoresearch_holder = None
        if autoresearch_holder is not None:
            _emit_tick_row(
                config,
                action="noop",
                decision="autoresearch-held",
                issue_number=None,
                run_id=None,
                duration_ms=int((time.monotonic() - started_monotonic) * 1000),
                iteration_id=iteration_id,
                harness_version_id=harness_version_id,
            )
            return 0

        # 2. Recovery sweep FIRST (before paused/budget checks).
        try:
            recovery.sweep(
                state,
                gh,
                config.factory_repo,
                config.target_repo,
                config.runs_dir,
            )
        except Exception as exc:  # noqa: BLE001
            _emit_event("orchestrator.recovery_failed", error=str(exc))

        # 3. factory:paused check.
        if _is_factory_paused(gh, [config.factory_repo, config.target_repo]):
            _emit_tick_row(
                config,
                action="paused",
                decision="factory-paused-label",
                issue_number=None,
                run_id=None,
                duration_ms=int((time.monotonic() - started_monotonic) * 1000),
                iteration_id=iteration_id,
                harness_version_id=harness_version_id,
            )
            return 0

        # 4. Daily usd_signal budget check.
        if cost_ledger.budget_exceeded(today_utc):
            anchor = _ensure_paused_anchor(gh, config.target_repo)
            if anchor is not None:
                try:
                    gh.add_label(config.target_repo, anchor, labels.PAUSED)
                    state.record_label_transition(
                        anchor,
                        op="add",
                        label=labels.PAUSED,
                        role="orchestrator",
                        run_id=None,
                    )
                except Exception:  # noqa: BLE001
                    logger.warning("orchestrator.paused_label_failed")
            _emit_tick_row(
                config,
                action="paused",
                decision="budget-exceeded",
                issue_number=anchor,
                run_id=None,
                duration_ms=int((time.monotonic() - started_monotonic) * 1000),
                iteration_id=iteration_id,
                harness_version_id=harness_version_id,
            )
            return 0

        # 5. Pick action.
        pinned_skip_reason: str | None = None
        if pin_issue_number is not None:
            action, pinned_skip_reason = _pick_action_for_issue(
                gh, config.target_repo, pin_issue_number
            )
        else:
            action = _pick_next_action(gh, config.target_repo, state)
        if action is None:
            decision = (
                pinned_skip_reason if pinned_skip_reason is not None else "no-eligible-issues"
            )
            if skip_reason_out is not None and pinned_skip_reason is not None:
                skip_reason_out["reason"] = pinned_skip_reason
            _emit_tick_row(
                config,
                action="noop",
                decision=decision,
                issue_number=pin_issue_number,
                run_id=None,
                duration_ms=int((time.monotonic() - started_monotonic) * 1000),
                iteration_id=iteration_id,
                harness_version_id=harness_version_id,
            )
            return 0

        # 5b. R4 ceiling check (fix-pr only): each gate fires BEFORE
        # fix_attempts=2 to stop bad loops from burning cost. ANY trip
        # escalates the issue to factory:needs-human and SKIPS the
        # coder dispatch -- we record an escalation_reasons row +
        # emit a "ceiling-escalated" tick row so retros can attribute.
        # Fresh "implement" on factory:accepted is NOT subject to
        # ceilings; only retries on an existing PR.
        if action.kind == "fix-pr" and action.issue_number is not None:
            try:
                ceiling = _check_escalation_ceilings(
                    state,
                    config,
                    gh,
                    action.issue_number,
                    action.pr_number,
                )
            except Exception as exc:  # noqa: BLE001 -- gate must never crash the tick
                logger.warning(
                    "orchestrator.r4_check_failed",
                    extra={"issue_number": action.issue_number, "error": str(exc)},
                )
                ceiling = None
            if ceiling is not None:
                reason, gate = ceiling
                _apply_ceiling_escalation(
                    state,
                    config,
                    gh,
                    action.issue_number,
                    action.pr_number,
                    run_id,
                    reason,
                    gate,
                )
                _emit_tick_row(
                    config,
                    action=action.kind,
                    decision=f"ceiling-{gate}",
                    issue_number=action.issue_number,
                    run_id=run_id,
                    duration_ms=int((time.monotonic() - started_monotonic) * 1000),
                    iteration_id=iteration_id,
                    harness_version_id=harness_version_id,
                )
                return 0

        # 6. Dispatch. H3 Inv 3: wrap in a heartbeat so journalctl /
        # _dashboard.sh can prove the tick is alive during the long
        # subprocess invocation (claude can run 20 min on the coder).
        # The heartbeat context-manager's finally clause stops the
        # thread before SubprocessUnkillable handling runs.
        auto_merge_outcome: str | None = None
        try:
            with _heartbeat(config, action=action.kind, run_id=run_id):
                auto_merge_outcome = _dispatch_workflow(
                    action,
                    config,
                    state,
                    gh,
                    cost_ledger,
                    run_id,
                    iteration_id=iteration_id,
                )
        except SubprocessUnkillable as exc:
            _handle_subprocess_unkillable(exc, action, config, gh, state, run_id)
            _emit_tick_row(
                config,
                action=action.kind,
                decision="subprocess-unkillable",
                issue_number=action.issue_number,
                run_id=run_id,
                duration_ms=int((time.monotonic() - started_monotonic) * 1000),
                iteration_id=iteration_id,
                harness_version_id=harness_version_id,
            )
            return 0

        _emit_tick_row(
            config,
            action=action.kind,
            decision="dispatched",
            issue_number=action.issue_number,
            run_id=run_id,
            duration_ms=int((time.monotonic() - started_monotonic) * 1000),
            iteration_id=iteration_id,
            auto_merge_outcome=auto_merge_outcome,
            harness_version_id=harness_version_id,
        )
        return 0
    finally:
        state.close()
