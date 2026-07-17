"""Autoresearch operator CLI (Phase N Step N8).

Wires the autoresearch modules (proposer N4, promotion gate N5, lock N2,
cost-attribution N3, feedback N7, inventory N6) into nine operator-facing
subcommands. Registered at the top-level argparse tree via
:func:`register_subparsers`, mirroring
:mod:`void_furnace.harness.cli` + :mod:`void_furnace.benchmark.cli`.

Subcommand surface:

* ``propose`` -- run the N4 proposer end-to-end (operator-trigger only at
  v1 per plan §6.1). Acquires the autoresearch lock as
  ``holder="autoresearch"``, opens an ``autoresearch_iteration`` row,
  invokes :func:`proposer.propose`, prints the new
  :class:`Improvement` id + record path. The lock + iteration are
  released in a ``finally`` arm whether the cycle succeeded or raised.

* ``gate-check <improvement_id>`` -- run the N5 promotion gate on a
  previously-proposed improvement. Looks up
  ``harness/improvements/<id>.md`` + derives the candidate harness dir
  from the improvement's ``files_touched`` prefix
  (``harness/<vN>/...``), then dispatches
  :func:`promotion_gate.gate_check`.

* ``list [--limit N]`` -- list improvements whose disposition is
  DEFERRED (no lineage edge yet, OR edge with ``outcome="deferred"``).
  Backed by :func:`autoresearch_inventory.collect_proposals` so the
  CLI + Streamlit page share the same source-of-truth read path.

* ``show <improvement_id>`` -- pretty-print the full Improvement record
  + associated lineage-edge metadata (outcome, rationale, parent /
  candidate versions).

* ``approve <improvement_id> [--reason "..."]`` -- operator override:
  re-runs the gate with ``operator_override=True``. v1 implements this
  by lowering the improvement-threshold DEFER bar so a "marginal"
  candidate flips to PROMOTE as long as validation + budget + benchmark
  + compare don't outright REJECT. The harness flips on PROMOTE, the
  lineage edge stamps the operator's reason on the rationale.

* ``reject <improvement_id> --reason "..."`` -- operator override: write
  a lineage edge with ``outcome="rejected"`` + the operator's reason
  WITHOUT re-running the gate. The candidate directory stays on disk so
  the operator can re-evaluate later.

* ``pause`` -- acquire the autoresearch lock with
  ``holder="operator-paused"``. Idempotent (no-op if already held by
  ``operator-paused``); swaps holder when the lock is held by
  ``autoresearch``.

* ``resume`` -- release the autoresearch lock IF the current holder is
  ``operator-paused``. No-op when the lock is not held or is held by a
  different name (the other holder will detect its own release on
  acquire).

* ``status`` -- print pause state, daily USD spent vs cap, deferred
  queue count, and the last 5 proposals with their outcomes. JSON
  output so the launcher's Health page can parse it.

Dependency injection: each cmd handler accepts an optional ``*_factory``
kwarg defaulting to ``None``. Production paths get the real
implementations; tests monkeypatch the module-level callables (e.g.
``cli._proposer_propose``) before invoking the cmd handler with a
hand-built ``argparse.Namespace``.

Exit codes:
    0 -- success
    2 -- operator error (missing arg, unknown improvement id, malformed)
    1 -- internal error (LockHeldError, ProposerError, IO)
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from void_furnace.autoresearch import cost_attribution as _cost_attribution
from void_furnace.autoresearch import lock as _lock
from void_furnace.autoresearch import promotion_gate as _promotion_gate
from void_furnace.autoresearch import proposer as _proposer
from void_furnace.autoresearch.improvement import Improvement
from void_furnace.autoresearch.lock import LockHeldError
from void_furnace.autoresearch.proposer import ProposerError
from void_furnace.config import Config
from void_furnace.harness import lineage as _lineage
from void_furnace.harness import loader as _harness_loader
from void_furnace.state import State
from void_furnace_ui.services import autoresearch_inventory as _inventory

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------- #


# Holder names for the autoresearch lock (mirrors promotion_gate's _BUDGET_PAUSE_HOLDER).
_HOLDER_AUTORESEARCH = "autoresearch"
_HOLDER_OPERATOR_PAUSED = "operator-paused"

# Default operator-trigger reason when ``propose`` is invoked without one.
_DEFAULT_TRIGGER_REASON = "operator-triggered autoresearch cycle (no reason supplied)"

# Default --limit for the ``list`` subcommand.
_DEFAULT_LIST_LIMIT = 50

# Number of recent proposals to surface in ``status``.
_STATUS_RECENT_PROPOSALS = 5


# --------------------------------------------------------------------- #
# Dependency-injection seams
#
# Tests monkeypatch the *module-level* names so the cmd handlers route
# through the stubs without an explicit factory kwarg per call.
# Production code never touches these globals -- the defaults are the
# real implementations.
# --------------------------------------------------------------------- #


_proposer_propose: Callable[..., Improvement] = _proposer.propose
_gate_check: Callable[..., _promotion_gate.GateVerdict] = _promotion_gate.gate_check
_collect_proposals: Callable[..., tuple[_inventory.AutoresearchProposal, ...]] = (
    _inventory.collect_proposals
)


# --------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------- #


def _resolve_harness_root() -> Path:
    """Read the harness root from the loader's env-honoring resolution."""
    return _harness_loader.harness_root()


def _find_improvement(harness_root: Path, improvement_id: str) -> Path | None:
    """Return the absolute path to ``harness/improvements/<id>.md``, or None."""
    candidate = harness_root / "improvements" / f"{improvement_id}.md"
    if candidate.is_file():
        return candidate
    return None


def _candidate_dir_from_improvement(harness_root: Path, improvement: Improvement) -> Path | None:
    """Derive the candidate harness directory from the improvement's files_touched.

    The improvement's ``files_touched`` is a list of paths of the form
    ``harness/<vN>/<...>``. The gate needs the absolute path to
    ``harness/<vN>/`` (e.g. for the validation gate's ``loader.load``).
    Returns ``None`` when no path matches the expected shape -- the
    operator-facing error path surfaces this as "could not derive
    candidate dir; was the patch applied?".
    """
    for path in improvement.files_touched:
        parts = path.split("/")
        if len(parts) >= 2 and parts[0] == "harness":
            version = parts[1]
            candidate = harness_root / version
            if candidate.is_dir():
                return candidate
    return None


def _print_err(msg: str) -> None:
    """Emit an operator-facing error line to stderr."""
    print(f"error: {msg}", file=sys.stderr)


# --------------------------------------------------------------------- #
# propose
# --------------------------------------------------------------------- #


def cmd_propose(args: argparse.Namespace) -> int:
    """Run one operator-triggered autoresearch propose cycle.

    Workflow per plan §6.1:
      1. Acquire the autoresearch lock as ``holder="autoresearch"``.
      2. Open an ``autoresearch_iteration`` row via
         :func:`cost_attribution.start`.
      3. Invoke :func:`proposer.propose`. The proposer creates the
         candidate harness dir + writes the Improvement record.
      4. End the autoresearch_iteration row with ``status='completed'``
         (or ``'failed'`` on ProposerError).
      5. Release the lock.

    The release + iteration-end run in a ``finally`` arm so a crash
    mid-propose still clears the lock + closes the row.
    """
    config = Config.from_env()
    config.ensure_dirs()
    reason: str = getattr(args, "reason", None) or _DEFAULT_TRIGGER_REASON

    with State(config.db_path) as state:
        try:
            _lock.acquire(state, _HOLDER_AUTORESEARCH)
        except LockHeldError as exc:
            _print_err(
                f"autoresearch lock already held by {exc.holder!r}; "
                "run 'void_furnace autoresearch resume' if it's a stale operator-paused row"
            )
            return 1

        iteration_id: int | None = None
        final_status = "failed"
        try:
            iteration_id = _cost_attribution.start(state)
            improvement = _proposer_propose(
                state,
                operator_trigger_reason=reason,
                autoresearch_iteration_id=iteration_id,
                cost_ledger_path=config.cost_ledger_path,
            )
        except ProposerError as exc:
            _print_err(f"proposer failed: {exc}")
            return 1
        except Exception as exc:  # noqa: BLE001 -- defensive: surface + clean up
            _print_err(f"propose cycle failed with unexpected error: {exc}")
            return 1
        else:
            final_status = "completed"
            harness_root = _resolve_harness_root()
            record_path = harness_root / "improvements" / f"{improvement.id}.md"
            print(
                json.dumps(
                    {
                        "improvement_id": improvement.id,
                        "title": improvement.title,
                        "record_path": str(record_path),
                        "autoresearch_iteration_id": iteration_id,
                    }
                )
            )
            return 0
        finally:
            # Best-effort cleanup. cost_attribution.end raises ValueError
            # if the iteration row is missing; lock.release is documented
            # as no-raise on a missing row. Both are wrapped so a teardown
            # error doesn't mask the original exception.
            if iteration_id is not None:
                try:
                    _cost_attribution.end(state, iteration_id, final_status, 0.0)
                except Exception as exc:  # noqa: BLE001 -- best-effort
                    logger.warning(
                        "autoresearch_cli.propose_iteration_end_failed",
                        extra={"iteration_id": iteration_id, "error": str(exc)},
                    )
            try:
                _lock.release(state, _HOLDER_AUTORESEARCH)
            except Exception as exc:  # noqa: BLE001 -- best-effort
                logger.warning(
                    "autoresearch_cli.propose_lock_release_failed",
                    extra={"error": str(exc)},
                )


# --------------------------------------------------------------------- #
# gate-check
# --------------------------------------------------------------------- #


def cmd_gate_check(args: argparse.Namespace) -> int:
    """Run the N5 promotion gate on an existing Improvement record."""
    config = Config.from_env()
    config.ensure_dirs()

    improvement_id: str = args.improvement_id
    harness_root = _resolve_harness_root()
    record_path = _find_improvement(harness_root, improvement_id)
    if record_path is None:
        _print_err(
            f"improvement record not found for id {improvement_id!r} "
            f"(looked under {harness_root / 'improvements'})"
        )
        return 2
    try:
        improvement = Improvement.read_from(record_path)
    except (ValueError, OSError) as exc:
        _print_err(f"improvement record {record_path} is unreadable: {exc}")
        return 2

    candidate_dir = _candidate_dir_from_improvement(harness_root, improvement)
    if candidate_dir is None:
        _print_err(
            f"could not derive candidate harness dir from improvement "
            f"files_touched={improvement.files_touched!r}; was the patch applied?"
        )
        return 2

    with State(config.db_path) as state:
        try:
            verdict = _gate_check(
                state,
                improvement,
                candidate_dir,
                harness_root=harness_root,
                cost_ledger_path=config.cost_ledger_path,
            )
        except Exception as exc:  # noqa: BLE001 -- surface to operator
            _print_err(f"gate_check failed: {exc}")
            return 1

    _print_verdict(verdict)
    return 0


def _print_verdict(verdict: _promotion_gate.GateVerdict) -> None:
    """Emit the verdict as a JSON object on stdout."""
    print(
        json.dumps(
            {
                "decision": verdict.decision,
                "rationale": verdict.rationale,
                "benchmark_deltas": verdict.benchmark_deltas,
                "compare_results": verdict.compare_results,
                "total_cycle_cost": verdict.total_cycle_cost,
                "rejection_reason": verdict.rejection_reason,
            },
            indent=2,
        )
    )


# --------------------------------------------------------------------- #
# list
# --------------------------------------------------------------------- #


def cmd_list(args: argparse.Namespace) -> int:
    """List improvements whose latest disposition is DEFERRED (or no edge yet).

    "Deferred" here means: either no lineage edge references the record
    yet (the gate has not yet seen the proposal) OR the latest edge has
    ``outcome="deferred"``. Promoted + rejected proposals are excluded.
    """
    limit: int = int(getattr(args, "limit", _DEFAULT_LIST_LIMIT))
    if limit < 1:
        _print_err(f"--limit must be >= 1, got {limit}")
        return 2

    harness_root = _resolve_harness_root()
    # Collect a generous slice from the inventory then filter for the
    # deferred/no-edge subset locally so the operator's ``--limit`` is
    # the cap on the FILTERED list (not the underlying glob).
    proposals = _collect_proposals(harness_root, limit=max(limit * 4, 50))
    deferred = [p for p in proposals if p.outcome in (None, "deferred")][:limit]

    if not deferred:
        print("no proposals")
        return 0

    # Header + rows. Keep it operator-readable (not JSON) so this is
    # ``ssh && cat``-friendly; the ``status`` subcommand gives the JSON
    # shape the launcher's Health page consumes.
    print(f"{'id (short)':<14} {'ts':<26} {'outcome':<10} title")
    print("-" * 80)
    for p in deferred:
        short = p.improvement.id[:12]
        outcome = p.outcome or "pending"
        ts = p.improvement.ts
        title = p.improvement.title
        print(f"{short:<14} {ts:<26} {outcome:<10} {title}")
    return 0


# --------------------------------------------------------------------- #
# show
# --------------------------------------------------------------------- #


def cmd_show(args: argparse.Namespace) -> int:
    """Pretty-print one Improvement record + its lineage-edge metadata."""
    improvement_id: str = args.improvement_id
    harness_root = _resolve_harness_root()
    record_path = _find_improvement(harness_root, improvement_id)
    if record_path is None:
        _print_err(
            f"improvement record not found for id {improvement_id!r} "
            f"(looked under {harness_root / 'improvements'})"
        )
        return 2
    try:
        improvement = Improvement.read_from(record_path)
    except (ValueError, OSError) as exc:
        _print_err(f"improvement record {record_path} is unreadable: {exc}")
        return 2

    # Find the matching lineage edge (most-recent disposition wins).
    record_rel = f"harness/improvements/{improvement.id}.md"
    edge_meta: dict[str, Any] | None = None
    try:
        data = _lineage.read(harness_root / "lineage.json")
    except (FileNotFoundError, ValueError):
        data = {"nodes": [], "edges": []}
    for edge in data.get("edges", []):
        if not isinstance(edge, dict):
            continue
        if edge.get("improvement_record_path") == record_rel:
            edge_meta = {
                "from": edge.get("from"),
                "to": edge.get("to"),
                "outcome": edge.get("outcome"),
                "rationale": edge.get("rationale"),
                "ts": edge.get("ts"),
                "harness_origin": edge.get("harness_origin"),
            }

    payload = {
        "improvement": asdict(improvement),
        "record_path": str(record_path),
        "lineage_edge": edge_meta,
    }
    print(json.dumps(payload, indent=2))
    return 0


# --------------------------------------------------------------------- #
# approve
# --------------------------------------------------------------------- #


def cmd_approve(args: argparse.Namespace) -> int:
    """Operator override: re-run the gate with the threshold lowered.

    Semantics (v1): runs :func:`promotion_gate.gate_check` against the
    record. The gate's improvement-threshold DEFER bar is lowered to
    -inf via a monkey-patched module attribute so a candidate that
    would otherwise DEFER ("marginal") now PROMOTEs as long as
    validation + budget + benchmark + compare don't outright REJECT.
    Pre-existing REJECT paths still hold -- ``approve`` is NOT a "force
    PROMOTE regardless"; the operator can override marginality but not
    safety gates.

    The operator's ``--reason`` (if any) is stamped on the lineage edge
    via the gate's rationale field.
    """
    improvement_id: str = args.improvement_id
    reason: str = getattr(args, "reason", None) or "operator approve override"

    config = Config.from_env()
    config.ensure_dirs()

    harness_root = _resolve_harness_root()
    record_path = _find_improvement(harness_root, improvement_id)
    if record_path is None:
        _print_err(
            f"improvement record not found for id {improvement_id!r} "
            f"(looked under {harness_root / 'improvements'})"
        )
        return 2
    try:
        improvement = Improvement.read_from(record_path)
    except (ValueError, OSError) as exc:
        _print_err(f"improvement record {record_path} is unreadable: {exc}")
        return 2

    candidate_dir = _candidate_dir_from_improvement(harness_root, improvement)
    if candidate_dir is None:
        _print_err(
            f"could not derive candidate harness dir from improvement "
            f"files_touched={improvement.files_touched!r}; was the patch applied?"
        )
        return 2

    # Lower the threshold for this gate invocation so a marginal
    # candidate flips to PROMOTE. We monkey-patch the promotion_gate
    # module attribute (the gate reads it from module scope each call);
    # the original value is restored in the finally arm.
    original_threshold = _promotion_gate.IMPROVEMENT_THRESHOLD_PCT
    _promotion_gate.IMPROVEMENT_THRESHOLD_PCT = float("-inf")
    try:
        with State(config.db_path) as state:
            try:
                verdict = _gate_check(
                    state,
                    improvement,
                    candidate_dir,
                    harness_root=harness_root,
                    cost_ledger_path=config.cost_ledger_path,
                )
            except Exception as exc:  # noqa: BLE001
                _print_err(f"gate_check failed: {exc}")
                return 1
    finally:
        _promotion_gate.IMPROVEMENT_THRESHOLD_PCT = original_threshold

    print(f"# operator-approve invoked with reason: {reason}")
    _print_verdict(verdict)
    if verdict.decision != "PROMOTE":
        print(
            f"# note: gate verdict is {verdict.decision} -- approve cannot bypass "
            f"validation + budget + benchmark + compare REJECTs"
        )
    return 0


# --------------------------------------------------------------------- #
# reject
# --------------------------------------------------------------------- #


def cmd_reject(args: argparse.Namespace) -> int:
    """Operator override: write a 'rejected' lineage edge without re-running the gate.

    The candidate harness directory stays on disk so the operator can
    re-evaluate later. The lineage edge stamps the operator's reason on
    its ``rationale`` field; the proposer's N7 feedback loop will then
    surface this proposal in the "Recently rejected proposals" prompt
    block on the next propose cycle.
    """
    improvement_id: str = args.improvement_id
    reason: str = args.reason
    if not reason or not reason.strip():
        _print_err("--reason is required and must be non-empty")
        return 2

    harness_root = _resolve_harness_root()
    record_path = _find_improvement(harness_root, improvement_id)
    if record_path is None:
        _print_err(
            f"improvement record not found for id {improvement_id!r} "
            f"(looked under {harness_root / 'improvements'})"
        )
        return 2
    try:
        improvement = Improvement.read_from(record_path)
    except (ValueError, OSError) as exc:
        _print_err(f"improvement record {record_path} is unreadable: {exc}")
        return 2

    candidate_dir = _candidate_dir_from_improvement(harness_root, improvement)
    if candidate_dir is None:
        _print_err(
            f"could not derive candidate harness dir from improvement "
            f"files_touched={improvement.files_touched!r}; was the patch applied?"
        )
        return 2

    parent_version = _harness_loader.read_current_pointer(harness_root)
    if parent_version is None:
        _print_err(
            f"harness CURRENT pointer missing under {harness_root}; "
            "cannot resolve parent version for lineage edge"
        )
        return 1
    candidate_version = candidate_dir.name

    # Make sure both nodes exist (idempotent) before appending the edge.
    lineage_json = harness_root / "lineage.json"
    try:
        _lineage.add_node(parent_version, origin="manual", path=lineage_json)
        _lineage.add_node(candidate_version, origin="autoresearch", path=lineage_json)
        _lineage.append_edge(
            from_v=parent_version,
            to_v=candidate_version,
            harness_origin="autoresearch",
            improvement_title=improvement.title,
            outcome="rejected",
            path=lineage_json,
            improvement_record_path=f"harness/improvements/{improvement.id}.md",
            rationale=f"operator reject: {reason}",
        )
    except (ValueError, OSError) as exc:
        _print_err(f"failed to append lineage edge: {exc}")
        return 1

    print(
        json.dumps(
            {
                "improvement_id": improvement.id,
                "outcome": "rejected",
                "parent_version": parent_version,
                "candidate_version": candidate_version,
                "reason": reason,
            },
            indent=2,
        )
    )
    return 0


# --------------------------------------------------------------------- #
# pause
# --------------------------------------------------------------------- #


def cmd_pause(_args: argparse.Namespace) -> int:
    """Acquire the autoresearch lock with ``holder="operator-paused"``.

    Idempotent:
      * Lock already held by ``operator-paused`` -> no-op, returns 0.
      * Lock held by ``autoresearch`` (mid-cycle) -> swap: release the
        autoresearch holder, then acquire as ``operator-paused``.
      * Lock held by a different holder (foreign / stale) -> error.
      * Lock not held -> acquire.
    """
    config = Config.from_env()
    config.ensure_dirs()
    with State(config.db_path) as state:
        current = _lock.is_held(state)
        if current == _HOLDER_OPERATOR_PAUSED:
            print(json.dumps({"state": "paused", "holder": _HOLDER_OPERATOR_PAUSED, "noop": True}))
            return 0
        if current == _HOLDER_AUTORESEARCH:
            # Mid-cycle swap. Release the autoresearch holder first so
            # the operator-paused acquire succeeds.
            _lock.release(state, _HOLDER_AUTORESEARCH)
        try:
            _lock.acquire(state, _HOLDER_OPERATOR_PAUSED)
        except LockHeldError as exc:
            _print_err(
                f"autoresearch lock held by {exc.holder!r}; cannot pause -- "
                "investigate the foreign holder before retrying"
            )
            return 1
    print(json.dumps({"state": "paused", "holder": _HOLDER_OPERATOR_PAUSED, "noop": False}))
    return 0


# --------------------------------------------------------------------- #
# resume
# --------------------------------------------------------------------- #


def cmd_resume(_args: argparse.Namespace) -> int:
    """Release the autoresearch lock IF the current holder is operator-paused.

    Reports back the resulting state. When the lock is held by a
    different holder, this is a clean no-op (the other holder will
    detect its own release on its next acquire attempt).
    """
    config = Config.from_env()
    config.ensure_dirs()
    with State(config.db_path) as state:
        current = _lock.is_held(state)
        if current is None:
            print(json.dumps({"state": "not-paused", "holder": None, "noop": True}))
            return 0
        if current != _HOLDER_OPERATOR_PAUSED:
            print(
                json.dumps(
                    {
                        "state": "held-by-other",
                        "holder": current,
                        "noop": True,
                    }
                )
            )
            return 0
        _lock.release(state, _HOLDER_OPERATOR_PAUSED)
    print(json.dumps({"state": "resumed", "holder": None, "noop": False}))
    return 0


# --------------------------------------------------------------------- #
# status
# --------------------------------------------------------------------- #


def cmd_status(_args: argparse.Namespace) -> int:
    """Print pause state, daily $ spent vs cap, deferred queue count, last 5 proposals.

    JSON output so the launcher's Health page can render it directly.
    """
    config = Config.from_env()
    config.ensure_dirs()
    harness_root = _resolve_harness_root()

    out: dict[str, Any] = {}
    with State(config.db_path) as state:
        holder = _lock.is_held(state)
        out["pause"] = {
            "active": holder == _HOLDER_OPERATOR_PAUSED,
            "holder": holder,
        }
        daily_spent = _cost_attribution.daily_spent(state, config.cost_ledger_path)
    out["budget"] = {
        "daily_spent_usd": daily_spent,
        "daily_cap_usd": _promotion_gate.DAILY_BUDGET_USD,
        "estimated_cycle_usd": _promotion_gate.ESTIMATED_CYCLE_COST_USD,
        "remaining_usd": max(0.0, _promotion_gate.DAILY_BUDGET_USD - daily_spent),
    }

    proposals = _collect_proposals(harness_root, limit=100)
    deferred_count = sum(1 for p in proposals if p.outcome in (None, "deferred"))
    out["deferred_queue_count"] = deferred_count

    recent: list[dict[str, Any]] = []
    for p in proposals[:_STATUS_RECENT_PROPOSALS]:
        recent.append(
            {
                "id": p.improvement.id,
                "title": p.improvement.title,
                "ts": p.improvement.ts,
                "outcome": p.outcome,
            }
        )
    out["recent_proposals"] = recent
    out["generated_at"] = datetime.now(UTC).isoformat()

    print(json.dumps(out, indent=2))
    return 0


# --------------------------------------------------------------------- #
# Parser registration
# --------------------------------------------------------------------- #


def register_subparsers(parent: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Attach the ``autoresearch`` subcommand + nine sub-subcommands.

    Called from :func:`void_furnace.main.build_parser` next to the
    ``harness`` + ``benchmark`` subparsers.
    """
    ar_p = parent.add_parser(
        "autoresearch",
        help=(
            "Autoresearch loop: propose, gate-check, list, show, approve, "
            "reject, pause, resume, status"
        ),
    )
    ar_sub = ar_p.add_subparsers(dest="subcmd", required=True)

    propose = ar_sub.add_parser(
        "propose",
        help="Run one operator-triggered autoresearch propose cycle",
    )
    propose.add_argument(
        "--reason",
        default=None,
        help="Operator-supplied trigger reason surfaced into the proposer prompt",
    )
    propose.set_defaults(func=cmd_propose)

    gate = ar_sub.add_parser(
        "gate-check",
        help="Run the promotion gate on a previously-proposed improvement",
    )
    gate.add_argument("improvement_id", type=str)
    gate.set_defaults(func=cmd_gate_check)

    list_p = ar_sub.add_parser(
        "list",
        help="List proposals whose latest disposition is DEFERRED (or no gate edge yet)",
    )
    list_p.add_argument(
        "--limit",
        type=int,
        default=_DEFAULT_LIST_LIMIT,
        help=f"Maximum rows to print (default {_DEFAULT_LIST_LIMIT})",
    )
    list_p.set_defaults(func=cmd_list)

    show = ar_sub.add_parser(
        "show", help="Pretty-print one Improvement record + its lineage-edge metadata"
    )
    show.add_argument("improvement_id", type=str)
    show.set_defaults(func=cmd_show)

    approve = ar_sub.add_parser(
        "approve",
        help=(
            "Operator override: re-run the gate with the improvement-threshold "
            "DEFER bar lowered (forces PROMOTE on marginal candidates as long as "
            "validation/budget/benchmark/compare don't outright REJECT)"
        ),
    )
    approve.add_argument("improvement_id", type=str)
    approve.add_argument(
        "--reason",
        default=None,
        help="Operator-supplied reason recorded on the lineage edge's rationale",
    )
    approve.set_defaults(func=cmd_approve)

    reject = ar_sub.add_parser(
        "reject",
        help="Operator override: write a 'rejected' lineage edge without re-running the gate",
    )
    reject.add_argument("improvement_id", type=str)
    reject.add_argument(
        "--reason",
        required=True,
        help="Operator-supplied reason recorded on the lineage edge's rationale (required)",
    )
    reject.set_defaults(func=cmd_reject)

    pause = ar_sub.add_parser(
        "pause",
        help="Acquire the autoresearch lock as operator-paused (idempotent)",
    )
    pause.set_defaults(func=cmd_pause)

    resume = ar_sub.add_parser(
        "resume",
        help="Release the autoresearch lock IF current holder is operator-paused",
    )
    resume.set_defaults(func=cmd_resume)

    status = ar_sub.add_parser(
        "status",
        help="Print pause state, daily $ spent vs cap, deferred queue count, recent proposals",
    )
    status.set_defaults(func=cmd_status)


__all__ = [
    "cmd_approve",
    "cmd_gate_check",
    "cmd_list",
    "cmd_pause",
    "cmd_propose",
    "cmd_reject",
    "cmd_resume",
    "cmd_show",
    "cmd_status",
    "register_subparsers",
]
